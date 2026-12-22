using Dapper;
using FluentAssertions;
using Npgsql;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;
using TTA.Tests.Integration.Infrastructure;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests verifying that the review video location, video timecodes and the clean time lock survive a round trip
/// through every write path and are returned by every read path, and that the database rejects inconsistent values.
/// </summary>
public class VideoTimecodePersistenceTests(DatabaseFixture fixture) : BaseIntegrationTest(fixture)
{
    private const string BusinessRuleViolation = "P0001";
    private const string ReviewVideoUrl = "https://video.example/match.mp4";

    private readonly MatchRepository _matches = new(fixture.ConnectionFactory);
    private readonly GameEventRepository _events = new(fixture.ConnectionFactory);
    private readonly TimeAnchorRepository _anchors = new(fixture.ConnectionFactory);
    private readonly PlayerPresenceRepository _presences = new(fixture.ConnectionFactory);

    #region Matches

    /// <summary>
    /// Verifies that the review video location is persisted and returned by all match queries.
    /// </summary>
    [Fact]
    public async Task UpsertMatchAsync_ShouldExposeReviewVideoUrlInAllMatchQueries()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        var match = (await _matches.GetByIdAsync(seed.MatchId))!;
        match.ReviewVideoUrl.Should().BeNull("existing matches have no review video");
        var ownerId = await GetTournamentOwnerAsync(match.TournamentId);

        // Act
        match.ReviewVideoUrl = ReviewVideoUrl;
        var saved = await _matches.UpsertMatchAsync(match);
        await _matches.CatchMatchAsync(seed.MatchId, seed.HomeTeamId, ownerId);

        // Assert
        saved.ReviewVideoUrl.Should().Be(ReviewVideoUrl);
        (await _matches.GetByIdAsync(seed.MatchId))!.ReviewVideoUrl.Should().Be(ReviewVideoUrl);

        var details = (IDictionary<string, object?>)(await _matches.GetMatchByIdWithDetailsAsync(seed.MatchId))!;
        details["reviewvideourl"].Should().Be(ReviewVideoUrl);

        var tournamentMatch = (IDictionary<string, object?>)(await _matches.GetByTournamentIdAsync(match.TournamentId)).Single();
        tournamentMatch["reviewvideourl"].Should().Be(ReviewVideoUrl);

        var tracked = (await _matches.GetCatchedMatchesByUserIdAsync(ownerId)).Should().ContainSingle().Subject;
        tracked.ReviewVideoUrl.Should().Be(ReviewVideoUrl);
        tracked.TrackedTeamId.Should().Be(seed.HomeTeamId);

        var snapshot = await _matches.GetMatchAnalysisSnapshotAsync(seed.MatchId, seed.HomeTeamId);
        snapshot!.Context.ReviewVideoUrl.Should().Be(ReviewVideoUrl);
    }

    #endregion

    #region Game events and reports

    /// <summary>
    /// Verifies that the video timecode and the clean time lock are persisted and returned by all event queries and the player report.
    /// </summary>
    [Fact]
    public async Task UpsertGameEvents_ShouldExposeLockAndVideoTimecodeInAllEventQueries()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        var gameEvent = seed.CreateLockedEvent(90, 75);
        gameEvent.VideoTimeSec = 1290.125;

        // Act
        var saved = (await _events.UpsertAsync(seed.MatchId, [gameEvent])).Single();

        // Assert
        AssertLocked(saved.IsNormalizedTimeLocked, saved.VideoTimeSec, saved.NormalizedMatchTime);

        var entity = (await _events.GetByIdAsync(gameEvent.Id))!;
        AssertLocked(entity.IsNormalizedTimeLocked, entity.VideoTimeSec, entity.NormalizedMatchTime);

        var detailed = (await _events.GetByIdWithDetailsAsync(gameEvent.Id))!;
        AssertLocked(detailed.IsNormalizedTimeLocked, detailed.VideoTimeSec, detailed.NormalizedMatchTime);

        var timelineItem = (await _events.GetMatchEventsAsync(seed.MatchId)).Single();
        AssertLocked(timelineItem.IsNormalizedTimeLocked, timelineItem.VideoTimeSec, timelineItem.NormalizedMatchTime);

        var reportRow = (await _matches.GetPlayerDetailedReportAsync(seed.MatchId, seed.HomeLineupId)).Single();
        AssertLocked(reportRow.IsNormalizedTimeLocked, reportRow.VideoTimeSec, reportRow.NormalizedMatchTime);

        static void AssertLocked(bool? isLocked, double? videoTimeSec, TimeSpan? cleanTime)
        {
            isLocked.Should().BeTrue();
            videoTimeSec.Should().Be(1290.125);
            cleanTime.Should().Be(TimeSpan.FromSeconds(75));
        }
    }

    /// <summary>
    /// Verifies that updating an event replaces its lock and video timecode, including an explicit unlock.
    /// </summary>
    [Fact]
    public async Task UpsertGameEvents_ShouldReplaceLockAndVideoTimecode_WhenEventExists()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        var gameEvent = seed.CreateLockedEvent(90, 75);
        gameEvent.VideoTimeSec = 100;
        await _events.UpsertAsync(seed.MatchId, [gameEvent]);

        // Act
        gameEvent.IsNormalizedTimeLocked = false;
        gameEvent.VideoTimeSec = 0;
        await _events.UpsertAsync(seed.MatchId, [gameEvent]);

        // Assert
        var persisted = (await _events.GetByIdAsync(gameEvent.Id))!;
        persisted.IsNormalizedTimeLocked.Should().BeFalse();
        persisted.VideoTimeSec.Should().Be(0);
        persisted.NormalizedMatchTime.Should().Be(TimeSpan.FromSeconds(75));
    }

    /// <summary>
    /// Verifies that the report row of a player without events has no lock state instead of failing to materialize.
    /// </summary>
    [Fact]
    public async Task GetPlayerDetailedReportAsync_ShouldReturnNullLockState_WhenPlayerHasNoEvents()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);

        // Act
        var row = (await _matches.GetPlayerDetailedReportAsync(seed.MatchId, seed.HomeLineupId)).Single();

        // Assert
        row.EventId.Should().BeNull();
        row.IsNormalizedTimeLocked.Should().BeNull();
        row.VideoTimeSec.Should().BeNull();
    }

    #endregion

    #region Time anchors and presences

    /// <summary>
    /// Verifies that the video timecode of an anchor is persisted, updated and returned by the anchor queries.
    /// </summary>
    [Fact]
    public async Task UpsertTimeAnchors_ShouldPersistAndUpdateVideoTimecode()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        var anchor = seed.CreateAnchor(seed.HomeTeamId, TimeAnchorType.PeriodStart, 0);
        anchor.VideoTimeSec = 12.5;

        // Act & Assert: insert
        (await _anchors.UpsertAsync([anchor])).Single().VideoTimeSec.Should().Be(12.5);
        (await _anchors.GetByIdAsync(anchor.Id))!.VideoTimeSec.Should().Be(12.5);

        // Act & Assert: update
        anchor.VideoTimeSec = 13.75;
        await _anchors.UpsertAsync([anchor]);
        (await _anchors.GetMatchAnchorsAsync(seed.MatchId)).Single().VideoTimeSec.Should().Be(13.75);
    }

    /// <summary>
    /// Verifies that a substitution persists the video offset on the outgoing and the incoming presence.
    /// </summary>
    [Fact]
    public async Task RecordSubstitutionAsync_ShouldPersistVideoOffsetsOfBothPlayers()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        var outgoing = seed.CreatePresence(timeInVideoSec: 10);
        await _presences.RecordPresenceAsync(outgoing);
        outgoing.TimeOut = outgoing.TimeIn.AddSeconds(100);
        outgoing.TimeOutVideoSec = 110.5;
        var incoming = seed.CreatePresence(timeInVideoSec: 110.5);
        incoming.MatchLineupId = seed.GuestLineupId;
        incoming.TimeIn = outgoing.TimeOut.Value;

        // Act
        await _presences.RecordSubstitutionAsync(outgoing, incoming);

        // Assert
        var persisted = (await _presences.GetMatchPresenceAsync(seed.MatchId)).ToDictionary(p => p.Id);
        persisted[outgoing.Id].TimeInVideoSec.Should().Be(10);
        persisted[outgoing.Id].TimeOutVideoSec.Should().Be(110.5);
        persisted[incoming.Id].TimeInVideoSec.Should().Be(110.5);
        persisted[incoming.Id].TimeOutVideoSec.Should().BeNull();
    }

    /// <summary>
    /// Verifies that the optional video offsets of the period start and end are applied to all affected presences.
    /// </summary>
    /// <param name="timeInVideoSec">The video offset of the period start.</param>
    /// <param name="timeOutVideoSec">The video offset of the period end.</param>
    [Theory]
    [InlineData(5.5, 485.25)]
    [InlineData(5.5, null)]
    [InlineData(null, 485.25)]
    [InlineData(null, null)]
    public async Task InitializeAndClosePresences_ShouldPersistOptionalVideoOffsets(double? timeInVideoSec, double? timeOutVideoSec)
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);

        // Act
        await _presences.InitializePeriodPresenceAsync(
            seed.MatchId,
            1,
            MatchTimelineSeed.PeriodStart,
            [(Guid.NewGuid(), seed.HomeLineupId), (Guid.NewGuid(), seed.GuestLineupId)],
            timeInVideoSec);
        await _presences.CloseActivePresencesAsync(
            seed.MatchId, 1, MatchTimelineSeed.PeriodStart.AddMinutes(8), timeOutVideoSec: timeOutVideoSec);

        // Assert
        (await _presences.GetMatchPresenceAsync(seed.MatchId)).Should().HaveCount(2).And.OnlyContain(p =>
            p.TimeOut != null && p.TimeInVideoSec == timeInVideoSec && p.TimeOutVideoSec == timeOutVideoSec);
    }

    /// <summary>
    /// Verifies that presences cannot be closed at a video offset before they were opened and stay open on failure.
    /// </summary>
    [Fact]
    public async Task CloseActivePresencesAsync_ShouldRaiseP0001_WhenVideoOffsetPrecedesEntry()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        await _presences.RecordPresenceAsync(seed.CreatePresence(timeInVideoSec: 50));

        // Act
        var act = async () => await _presences.CloseActivePresencesAsync(
            seed.MatchId, 1, MatchTimelineSeed.PeriodStart.AddMinutes(8), timeOutVideoSec: 49.9);

        // Assert
        (await act.Should().ThrowAsync<PostgresException>()).Which.SqlState.Should().Be(BusinessRuleViolation);
        (await _presences.GetMatchPresenceAsync(seed.MatchId)).Single().TimeOut.Should().BeNull();
    }

    #endregion

    #region Batch synchronization

    /// <summary>
    /// Verifies that a synchronized batch persists the video timecodes and lock of all its items and updates them on a repeated sync.
    /// </summary>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldPersistAndUpdateVideoTimecodesAndLock()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        var gameEvent = seed.CreateLockedEvent(90, 75);
        var anchor = seed.CreateAnchor(seed.HomeTeamId, TimeAnchorType.PeriodStart, 0);
        var presence = seed.CreatePresence();

        foreach (var shift in new[] { 0d, 1.5 })
        {
            gameEvent.VideoTimeSec = 100 + shift;
            anchor.VideoTimeSec = 10 + shift;
            presence.TimeInVideoSec = 10 + shift;
            presence.TimeOut = presence.TimeIn.AddSeconds(100);
            presence.TimeOutVideoSec = 110 + shift;

            // Act
            await _matches.SyncMatchBatchAsync(seed.MatchId, [gameEvent], [anchor], [presence]);

            // Assert
            var persistedEvent = (await _events.GetByIdAsync(gameEvent.Id))!;
            persistedEvent.VideoTimeSec.Should().Be(100 + shift);
            persistedEvent.IsNormalizedTimeLocked.Should().BeTrue();
            persistedEvent.NormalizedMatchTime.Should().Be(TimeSpan.FromSeconds(75));
            (await _anchors.GetByIdAsync(anchor.Id))!.VideoTimeSec.Should().Be(10 + shift);
            var persistedPresence = (await _presences.GetMatchPresenceAsync(seed.MatchId)).Single();
            persistedPresence.TimeInVideoSec.Should().Be(10 + shift);
            persistedPresence.TimeOutVideoSec.Should().Be(110 + shift);
        }
    }

    /// <summary>
    /// Verifies how a repeated sync of an event resolves its clean time and lock:
    /// a locked payload always wins, an unlocked payload without clean time keeps the stored state,
    /// and an unlocked payload with clean time replaces it.
    /// </summary>
    /// <param name="storedLocked">Whether the stored event is locked (its clean time is 75 seconds).</param>
    /// <param name="incomingSeconds">The clean time of the repeated payload.</param>
    /// <param name="incomingLocked">Whether the repeated payload is locked.</param>
    /// <param name="expectedSeconds">The expected clean time.</param>
    /// <param name="expectedLocked">The expected lock state.</param>
    [Theory]
    [InlineData(false, 80, true, 80, true)]
    [InlineData(true, 80, true, 80, true)]
    [InlineData(true, null, false, 75, true)]
    [InlineData(false, null, false, 75, false)]
    [InlineData(true, 80, false, 80, false)]
    public async Task SyncMatchBatchAsync_ShouldResolveCleanTimeAndLock_OnConflict(
        bool storedLocked, int? incomingSeconds, bool incomingLocked, int expectedSeconds, bool expectedLocked)
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        var gameEvent = seed.CreateLockedEvent(90, 75);
        gameEvent.IsNormalizedTimeLocked = storedLocked;
        await _matches.SyncMatchBatchAsync(seed.MatchId, [gameEvent], [], []);

        // Act
        gameEvent.NormalizedMatchTime = incomingSeconds is { } seconds ? TimeSpan.FromSeconds(seconds) : null;
        gameEvent.IsNormalizedTimeLocked = incomingLocked;
        await _matches.SyncMatchBatchAsync(seed.MatchId, [gameEvent], [], []);

        // Assert
        var persisted = (await _events.GetByIdAsync(gameEvent.Id))!;
        persisted.NormalizedMatchTime.Should().Be(TimeSpan.FromSeconds(expectedSeconds));
        persisted.IsNormalizedTimeLocked.Should().Be(expectedLocked);
    }

    #endregion

    #region Constraints and script idempotency

    /// <summary>
    /// Verifies that the database itself rejects negative timecodes, reversed presences and locks without clean time.
    /// </summary>
    /// <param name="updateSql">The statement that violates the constraint.</param>
    /// <param name="constraintName">The constraint expected to reject the statement.</param>
    [Theory]
    [InlineData("UPDATE public.gameevents SET videotimesec = -0.1", "chk_gameevents_videotimesec_non_negative")]
    [InlineData("UPDATE public.gameevents SET normalizedmatchtime = INTERVAL '-1 second'", "chk_gameevents_normalized_time_non_negative")]
    [InlineData("UPDATE public.gameevents SET isnormalizedtimelocked = TRUE, normalizedmatchtime = NULL", "chk_gameevents_locked_requires_normalized_time")]
    [InlineData("UPDATE public.timeanchors SET videotimesec = -0.1", "chk_timeanchors_videotimesec_non_negative")]
    [InlineData("UPDATE public.playerpresences SET timeinvideosec = -0.1", "chk_playerpresences_timeinvideosec_non_negative")]
    [InlineData("UPDATE public.playerpresences SET timeoutvideosec = -0.1", "chk_playerpresences_timeoutvideosec_non_negative")]
    [InlineData("UPDATE public.playerpresences SET timeinvideosec = 10, timeoutvideosec = 9.9", "chk_playerpresences_timeoutvideosec_after_timeinvideosec")]
    public async Task Database_ShouldRejectInconsistentTimecodes(string updateSql, string constraintName)
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        await _matches.SyncMatchBatchAsync(
            seed.MatchId,
            [seed.CreateEvent(10)],
            [seed.CreateAnchor(seed.HomeTeamId, TimeAnchorType.PeriodStart, 0)],
            [seed.CreatePresence()]);
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var act = async () => await conn.ExecuteAsync(updateSql);

        // Assert
        var exception = (await act.Should().ThrowAsync<PostgresException>()).Which;
        exception.SqlState.Should().Be(PostgresErrorCodes.CheckViolation);
        exception.ConstraintName.Should().Be(constraintName);
    }

    /// <summary>
    /// Verifies that no routine changed for video timecodes is left with a second overload, which would make calls ambiguous
    /// after the routines script is applied to an existing database.
    /// </summary>
    /// <param name="routineName">The routine name.</param>
    [Theory]
    [InlineData("upsert_match")]
    [InlineData("record_player_presence")]
    [InlineData("init_period_presence")]
    [InlineData("close_active_presences")]
    public async Task Routine_ShouldHaveSingleOverload(string routineName)
    {
        // Arrange
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var overloads = await conn.ExecuteScalarAsync<long>(
            "SELECT COUNT(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname = @routineName",
            new { routineName });

        // Assert
        overloads.Should().Be(1);
    }

    #endregion

    private async Task<string> GetTournamentOwnerAsync(Guid tournamentId)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        return await conn.QuerySingleAsync<string>("SELECT ownerid FROM public.tournaments WHERE id = @tournamentId", new { tournamentId });
    }
}