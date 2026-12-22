using FluentAssertions;
using Npgsql;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;
using TTA.Tests.Integration.Infrastructure;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests for <c>public.normalize_match_events_time</c> with protocol-locked events.
/// Unless stated otherwise a period lasts 460 real seconds with a stoppage between seconds 200 and 260, so it has
/// 400 active seconds that are scaled to 480 clean seconds (coefficient 1.2 when nothing is locked).
/// </summary>
public class ProtocolLockedTimeNormalizationTests(DatabaseFixture fixture) : BaseIntegrationTest(fixture)
{
    private readonly GameEventRepository _events = new(fixture.ConnectionFactory);
    private readonly TimeAnchorRepository _anchors = new(fixture.ConnectionFactory);

    /// <summary>
    /// Verifies that a locked event keeps its protocol time while unlocked events are interpolated around it.
    /// </summary>
    [Fact]
    public async Task Normalize_ShouldKeepLockedEventAndInterpolateAroundIt_WhenPeriodHasLockedEvent()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        await InsertPeriodAsync(seed, seed.HomeTeamId);
        var locked = seed.CreateLockedEvent(100, 150);
        GameEvent[] unlocked = [seed.CreateEvent(0), seed.CreateEvent(50), seed.CreateEvent(150), seed.CreateEvent(300), seed.CreateEvent(460)];
        await _events.UpsertAsync(seed.MatchId, [locked, .. unlocked]);

        // Act
        await _events.NormalizeMatchEventsTimeAsync(seed.MatchId, seed.HomeTeamId);

        // Assert
        await AssertCleanSecondsAsync(unlocked, 0, 75, 205, 304, 480);
        await AssertUnchangedAsync(locked);
    }

    /// <summary>
    /// Verifies that repeating the normalization after an anchor change recomputes unlocked events only.
    /// </summary>
    [Fact]
    public async Task Normalize_ShouldRecomputeOnlyUnlockedEvents_WhenAnchorChanges()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        var periodEnd = await InsertPeriodAsync(seed, seed.HomeTeamId);
        var locked = seed.CreateLockedEvent(100, 150);
        var unlocked = seed.CreateEvent(150);
        await _events.UpsertAsync(seed.MatchId, [locked, unlocked]);
        await _events.NormalizeMatchEventsTimeAsync(seed.MatchId, seed.HomeTeamId);
        await AssertCleanSecondsAsync([unlocked], 205);

        // Act
        periodEnd.Timestamp = periodEnd.Timestamp.AddSeconds(100);
        await _anchors.UpsertAsync([periodEnd]);
        await _events.NormalizeMatchEventsTimeAsync(seed.MatchId, seed.HomeTeamId);

        // Assert
        await AssertCleanSecondsAsync([unlocked], 191.25);
        await AssertUnchangedAsync(locked);
    }

    /// <summary>
    /// Verifies that locked events of one stoppage, which share the same active time, are averaged into one knot
    /// instead of producing a zero-length interval.
    /// </summary>
    [Fact]
    public async Task Normalize_ShouldAverageLockedEvents_WhenTheyShareOneStoppage()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        await InsertPeriodAsync(seed, seed.HomeTeamId);
        var firstLocked = seed.CreateLockedEvent(210, 200);
        var secondLocked = seed.CreateLockedEvent(240, 260);
        GameEvent[] unlocked = [seed.CreateEvent(100), seed.CreateEvent(230), seed.CreateEvent(360)];
        await _events.UpsertAsync(seed.MatchId, [firstLocked, secondLocked, .. unlocked]);

        // Act
        await _events.NormalizeMatchEventsTimeAsync(seed.MatchId, seed.HomeTeamId);

        // Assert
        await AssertCleanSecondsAsync(unlocked, 115, 230, 355);
        await AssertUnchangedAsync(firstLocked, secondLocked);
    }

    /// <summary>
    /// Verifies that a protocol typo that runs backwards never makes unlocked events run backwards
    /// and that the mistyped locked rows are left for the analyst to correct.
    /// </summary>
    [Fact]
    public async Task Normalize_ShouldKeepUnlockedEventsNonDecreasing_WhenLockedTimesRunBackwards()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        await InsertPeriodAsync(seed, seed.HomeTeamId);
        var correct = seed.CreateLockedEvent(100, 300);
        var typo = seed.CreateLockedEvent(200, 120);
        GameEvent[] unlocked = [seed.CreateEvent(50), seed.CreateEvent(150), seed.CreateEvent(230), seed.CreateEvent(360)];
        await _events.UpsertAsync(seed.MatchId, [correct, typo, .. unlocked]);

        // Act
        await _events.NormalizeMatchEventsTimeAsync(seed.MatchId, seed.HomeTeamId);

        // Assert
        await AssertCleanSecondsAsync(unlocked, 150, 300, 300, 390);
        await AssertUnchangedAsync(correct, typo);
    }

    /// <summary>
    /// Verifies that locked times beyond the nominal period are clamped for interpolation only, and that locked events
    /// outside the active play do not move the period boundaries.
    /// </summary>
    [Fact]
    public async Task Normalize_ShouldStayWithinNominalPeriod_WhenLockedEventsExceedIt()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        await InsertPeriodAsync(seed, seed.HomeTeamId);
        var beforeStart = seed.CreateLockedEvent(-10, 40);
        var tooLong = seed.CreateLockedEvent(200, 600);
        var afterEnd = seed.CreateLockedEvent(500, 100);
        GameEvent[] unlocked = [seed.CreateEvent(0), seed.CreateEvent(100), seed.CreateEvent(360), seed.CreateEvent(460)];
        await _events.UpsertAsync(seed.MatchId, [beforeStart, tooLong, afterEnd, .. unlocked]);

        // Act
        await _events.NormalizeMatchEventsTimeAsync(seed.MatchId, seed.HomeTeamId);

        // Assert
        await AssertCleanSecondsAsync(unlocked, 0, 240, 480, 480);
        await AssertUnchangedAsync(beforeStart, tooLong, afterEnd);
    }

    /// <summary>
    /// Verifies that a period with only locked events does not need anchors and does not block other periods.
    /// </summary>
    [Fact]
    public async Task Normalize_ShouldSucceed_WhenPeriodWithoutAnchorsHasOnlyLockedEvents()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        await InsertPeriodAsync(seed, seed.HomeTeamId);
        var lockedWithoutAnchors = seed.CreateLockedEvent(30, 25, periodNumber: 2);
        var unlocked = seed.CreateEvent(100);
        await _events.UpsertAsync(seed.MatchId, [lockedWithoutAnchors, unlocked]);

        // Act
        await _events.NormalizeMatchEventsTimeAsync(seed.MatchId, seed.HomeTeamId);

        // Assert
        await AssertCleanSecondsAsync([unlocked], 120);
        await AssertUnchangedAsync(lockedWithoutAnchors);
    }

    /// <summary>
    /// Verifies that one unlocked event is enough to require anchors for its period and that nothing is changed on failure.
    /// </summary>
    [Fact]
    public async Task Normalize_ShouldRaiseP0001_WhenPeriodWithoutAnchorsHasUnlockedEvent()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        await InsertPeriodAsync(seed, seed.HomeTeamId);
        var normalizable = seed.CreateEvent(100);
        await _events.UpsertAsync(
            seed.MatchId,
            [normalizable, seed.CreateLockedEvent(30, 25, periodNumber: 2), seed.CreateEvent(40, periodNumber: 2)]);

        // Act
        var act = async () => await _events.NormalizeMatchEventsTimeAsync(seed.MatchId, seed.HomeTeamId);

        // Assert
        (await act.Should().ThrowAsync<PostgresException>()).Which.SqlState.Should().Be("P0001");
        (await _events.GetByIdAsync(normalizable.Id))!.NormalizedMatchTime.Should().BeNull();
    }

    /// <summary>
    /// Verifies that locked events of one team neither influence nor get changed by the normalization of the other team.
    /// </summary>
    [Fact]
    public async Task Normalize_ShouldIgnoreLockedEventsOfOpponent_WhenBothTeamsHaveEvents()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        await InsertPeriodAsync(seed, seed.HomeTeamId);
        await InsertPeriodAsync(seed, seed.GuestTeamId);
        var homeLocked = seed.CreateLockedEvent(100, 150);
        var homeUnlocked = seed.CreateEvent(50);
        var guestUnlocked = seed.CreateEvent(100);
        guestUnlocked.MatchLineupId = seed.GuestLineupId;
        await _events.UpsertAsync(seed.MatchId, [homeLocked, homeUnlocked, guestUnlocked]);

        // Act & Assert: the guest team is scaled linearly, the home team is not touched
        await _events.NormalizeMatchEventsTimeAsync(seed.MatchId, seed.GuestTeamId);
        await AssertCleanSecondsAsync([guestUnlocked], 120);
        (await _events.GetByIdAsync(homeUnlocked.Id))!.NormalizedMatchTime.Should().BeNull();

        // Act & Assert: the home team follows its own protocol, the guest team keeps its result
        await _events.NormalizeMatchEventsTimeAsync(seed.MatchId, seed.HomeTeamId);
        await AssertCleanSecondsAsync([homeUnlocked, guestUnlocked], 75, 120);
        await AssertUnchangedAsync(homeLocked);
    }

    /// <summary>
    /// Inserts the standard period 1 anchors of a team.
    /// </summary>
    /// <param name="seed">The seeded match.</param>
    /// <param name="teamId">The team perspective.</param>
    /// <returns>The closing anchor of the period.</returns>
    private async Task<TimeAnchor> InsertPeriodAsync(MatchTimelineSeed seed, Guid teamId)
    {
        var periodEnd = seed.CreateAnchor(teamId, TimeAnchorType.PeriodEnd, 460);
        await _anchors.UpsertAsync(
        [
            seed.CreateAnchor(teamId, TimeAnchorType.PeriodStart, 0),
            seed.CreateAnchor(teamId, TimeAnchorType.StoppageStart, 200),
            seed.CreateAnchor(teamId, TimeAnchorType.StoppageEnd, 260),
            periodEnd
        ]);

        return periodEnd;
    }

    /// <summary>
    /// Asserts the persisted clean time of each event, in order, with a tolerance of one millisecond.
    /// </summary>
    private async Task AssertCleanSecondsAsync(IReadOnlyList<GameEvent> events, params double[] expectedSeconds)
    {
        events.Should().HaveSameCount(expectedSeconds);
        for (var i = 0; i < events.Count; i++)
        {
            var persisted = await _events.GetByIdAsync(events[i].Id);
            persisted!.IsNormalizedTimeLocked.Should().BeFalse();
            persisted.NormalizedMatchTime.Should().BeCloseTo(
                TimeSpan.FromSeconds(expectedSeconds[i]), TimeSpan.FromMilliseconds(1), "event #{0} must be interpolated", i);
        }
    }

    /// <summary>
    /// Asserts that locked events still have exactly the clean time they were created with.
    /// </summary>
    private async Task AssertUnchangedAsync(params GameEvent[] lockedEvents)
    {
        foreach (var expected in lockedEvents)
        {
            var persisted = await _events.GetByIdAsync(expected.Id);
            persisted!.IsNormalizedTimeLocked.Should().BeTrue();
            persisted.NormalizedMatchTime.Should().Be(expected.NormalizedMatchTime);
        }
    }
}