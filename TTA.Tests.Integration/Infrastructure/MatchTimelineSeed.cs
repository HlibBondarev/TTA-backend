using Dapper;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Base;

namespace TTA.Tests.Integration.Infrastructure;

/// <summary>
/// A seeded match (4 periods of 8 nominal minutes) with one tracked lineup entry per team, plus factories for its timeline entities.
/// </summary>
/// <param name="MatchId">The seeded match.</param>
/// <param name="HomeTeamId">The home team.</param>
/// <param name="GuestTeamId">The guest team.</param>
/// <param name="HomeLineupId">A lineup entry of the home team.</param>
/// <param name="GuestLineupId">A lineup entry of the guest team.</param>
/// <param name="EventDefinitionId">A system event definition of a player action.</param>
public sealed record MatchTimelineSeed(
    Guid MatchId,
    Guid HomeTeamId,
    Guid GuestTeamId,
    Guid HomeLineupId,
    Guid GuestLineupId,
    Guid EventDefinitionId)
{
    /// <summary>
    /// The UTC start of every seeded period.
    /// </summary>
    public static readonly DateTime PeriodStart = new(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);

    /// <summary>
    /// Seeds the match through <see cref="MatchAnalysisSnapshotSeeder"/>.
    /// </summary>
    /// <param name="factory">The connection factory of the test database.</param>
    /// <returns>The identifiers of the seeded entities.</returns>
    public static async Task<MatchTimelineSeed> CreateAsync(IDbConnectionFactory factory)
    {
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(factory);
        using var conn = factory.CreateConnection();

        const string lineupSql = @"
            SELECT ml.id
            FROM public.matchlineups ml
            JOIN public.playerrosters pr ON pr.id = ml.playerrosterid
            WHERE ml.matchid = @MatchId AND pr.teamid = @teamId
            ORDER BY ml.number
            LIMIT 1;";

        return new MatchTimelineSeed(
            seeded.MatchId,
            seeded.HomeTeamId,
            seeded.GuestTeamId,
            await conn.QuerySingleAsync<Guid>(lineupSql, new { seeded.MatchId, teamId = seeded.HomeTeamId }),
            await conn.QuerySingleAsync<Guid>(lineupSql, new { seeded.MatchId, teamId = seeded.GuestTeamId }),
            seeded.SystemEventDefinitionIds[0]);
    }

    /// <summary>
    /// Creates an unlocked event of the home team without clean time.
    /// </summary>
    /// <param name="offsetSeconds">The offset of the event from <see cref="PeriodStart"/> in real seconds.</param>
    /// <param name="periodNumber">The period of the event.</param>
    /// <returns>The event model.</returns>
    public GameEvent CreateEvent(double offsetSeconds, int periodNumber = 1) => new()
    {
        Id = Guid.NewGuid(),
        MatchLineupId = HomeLineupId,
        EventDefinitionId = EventDefinitionId,
        PeriodNumber = periodNumber,
        EventTimestamp = PeriodStart.AddSeconds(offsetSeconds),
        CreatedAt = PeriodStart
    };

    /// <summary>
    /// Creates an event of the home team whose clean time is locked by the official protocol.
    /// </summary>
    /// <param name="offsetSeconds">The offset of the event from <see cref="PeriodStart"/> in real seconds.</param>
    /// <param name="cleanSeconds">The authoritative clean time in seconds.</param>
    /// <param name="periodNumber">The period of the event.</param>
    /// <returns>The event model.</returns>
    public GameEvent CreateLockedEvent(double offsetSeconds, double cleanSeconds, int periodNumber = 1)
    {
        var gameEvent = CreateEvent(offsetSeconds, periodNumber);
        gameEvent.NormalizedMatchTime = TimeSpan.FromSeconds(cleanSeconds);
        gameEvent.IsNormalizedTimeLocked = true;

        return gameEvent;
    }

    /// <summary>
    /// Creates a time anchor of the match.
    /// </summary>
    /// <param name="teamId">The team perspective of the anchor.</param>
    /// <param name="type">The anchor type.</param>
    /// <param name="offsetSeconds">The offset of the anchor from <see cref="PeriodStart"/> in real seconds.</param>
    /// <param name="periodNumber">The period of the anchor.</param>
    /// <returns>The anchor model.</returns>
    public TimeAnchor CreateAnchor(Guid teamId, TimeAnchorType type, double offsetSeconds, int periodNumber = 1) => new()
    {
        Id = Guid.NewGuid(),
        MatchId = MatchId,
        TeamId = teamId,
        PeriodNumber = periodNumber,
        Type = type,
        Timestamp = PeriodStart.AddSeconds(offsetSeconds)
    };

    /// <summary>
    /// Creates an open presence of the home lineup entry that starts together with the first period.
    /// </summary>
    /// <param name="timeInVideoSec">The optional review video offset of entering the field.</param>
    /// <returns>The presence model.</returns>
    public PlayerPresence CreatePresence(double? timeInVideoSec = null) => new()
    {
        Id = Guid.NewGuid(),
        MatchLineupId = HomeLineupId,
        PeriodNumber = 1,
        TimeIn = PeriodStart,
        TimeInVideoSec = timeInVideoSec
    };
}