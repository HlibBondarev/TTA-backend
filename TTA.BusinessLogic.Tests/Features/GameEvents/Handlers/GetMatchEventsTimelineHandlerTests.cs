using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.GameEvents.Handlers;
using TTA.BusinessLogic.Features.GameEvents.Queries;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Repository.Api;
using TTA.DataAccess.Repository.Projections;

namespace TTA.BusinessLogic.Tests.Features.GameEvents.Handlers;

/// <summary>
/// Unit tests for the <see cref="GetMatchEventsTimelineHandler"/> class.
/// Validates the mapping logic from raw repository data to a collection of DTOs.
/// </summary>
public class GetMatchEventsTimelineHandlerTests
{
    private readonly Mock<IGameEventRepository> _gameEventRepositoryMock;
    private readonly Mock<ILogger<GetMatchEventsTimelineHandler>> _loggerMock;
    private readonly GetMatchEventsTimelineHandler _handler;

    /// <summary>
    /// Initializes a new instance of the <see cref="GetMatchEventsTimelineHandlerTests"/> class.
    /// Sets up mocks and the handler under test.
    /// </summary>
    public GetMatchEventsTimelineHandlerTests()
    {
        _gameEventRepositoryMock = new Mock<IGameEventRepository>();
        _loggerMock = new Mock<ILogger<GetMatchEventsTimelineHandler>>();

        _handler = new GetMatchEventsTimelineHandler(
            _gameEventRepositoryMock.Object,
            _loggerMock.Object);
    }

    /// <summary>
    /// Verifies that the handler returns a collection of <see cref="GameEventResponse"/>
    /// when events exist for the given match.
    /// </summary>
    [Fact]
    public async Task Handle_Should_ReturnTimeline_When_EventsExist()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var query = new GetMatchEventsTimelineQuery(matchId);

        var rawEvents = new List<GameEventProjection>
        {
            CreateRawEvent(Guid.NewGuid(), "Goal", 1, score: 1),
            CreateRawEvent(Guid.NewGuid(), "Yellow Card", 2, score: 0),
            CreateRawEvent(Guid.NewGuid(), "Three-Point Shot", 3, score: 3)
        };

        _gameEventRepositoryMock
            .Setup(r => r.GetMatchEventsAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(rawEvents);

        // Act
        var result = await _handler.Handle(query, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        var resultList = result.ToList();
        resultList.Should().HaveCount(3);

        resultList[0].EventName.Should().Be("Goal");
        resultList[0].Score.Should().Be(1);
        resultList[0].PeriodNumber.Should().Be(1);

        resultList[1].EventName.Should().Be("Yellow Card");
        resultList[1].Score.Should().Be(0);
        resultList[1].PeriodNumber.Should().Be(2);

        resultList[2].EventName.Should().Be("Three-Point Shot");
        resultList[2].Score.Should().Be(3);
        resultList[2].PeriodNumber.Should().Be(3);

        _gameEventRepositoryMock.Verify(r => r.GetMatchEventsAsync(matchId, It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that the handler returns an empty collection when no events are found for the match.
    /// </summary>
    [Fact]
    public async Task Handle_Should_ReturnEmptyCollection_When_NoEventsExist()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var query = new GetMatchEventsTimelineQuery(matchId);

        _gameEventRepositoryMock
            .Setup(r => r.GetMatchEventsAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync([]);

        // Act
        var result = await _handler.Handle(query, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        result.Should().BeEmpty();

        _gameEventRepositoryMock.Verify(r => r.GetMatchEventsAsync(matchId, It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that the handler returns events in chronological order,
    /// sorted by PeriodNumber, then NormalizedMatchTime, then EventTimestamp,
    /// while preserving per-event disciplinary metadata.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnEventsInChronologicalOrder()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var query = new GetMatchEventsTimelineQuery(matchId);

        var event1 = CreateRawEvent(Guid.NewGuid(), "Early Event", 1, DateTime.UtcNow.AddMinutes(-20), TimeSpan.FromMinutes(10));
        var event2 = CreateRawEvent(Guid.NewGuid(), "Late Event", 2, DateTime.UtcNow.AddMinutes(-5), TimeSpan.FromMinutes(40)) with
        {
            FoulImpact = FoulImpact.PersonalFoul,
            PenaltyDurationSeconds = 18
        };
        var event3 = CreateRawEvent(Guid.NewGuid(), "Middle Event", 1, DateTime.UtcNow.AddMinutes(-15), TimeSpan.FromMinutes(25));

        // We return them out of order from the repository
        var rawEvents = new List<GameEventProjection> { event2, event1, event3 };

        _gameEventRepositoryMock
            .Setup(r => r.GetMatchEventsAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(rawEvents);

        // Act
        var result = (await _handler.Handle(query, CancellationToken.None)).ToList();

        // Assert
        result.Should().HaveCount(3);
        result[0].EventName.Should().Be("Early Event");
        result[1].EventName.Should().Be("Middle Event");
        result[2].EventName.Should().Be("Late Event");

        result[0].NormalizedMatchTime.Should().NotBeNull();
        result[1].NormalizedMatchTime.Should().NotBeNull();
        result[2].NormalizedMatchTime.Should().NotBeNull();
        result[0].NormalizedMatchTime!.Value.Should().BeLessThanOrEqualTo(result[1].NormalizedMatchTime!.Value);
        result[1].NormalizedMatchTime!.Value.Should().BeLessThanOrEqualTo(result[2].NormalizedMatchTime!.Value);

        var mappedEvent1 = result.Single(e => e.Id == event1.Id);
        mappedEvent1.FoulImpact.Should().Be(FoulImpact.None);
        mappedEvent1.PenaltyDurationSeconds.Should().BeNull();

        var mappedEvent2 = result.Single(e => e.Id == event2.Id);
        mappedEvent2.FoulImpact.Should().Be(FoulImpact.PersonalFoul);
        mappedEvent2.PenaltyDurationSeconds.Should().Be(18);
    }

    /// <summary>
    /// Verifies that events are ordered by PeriodNumber first, so a later-period event with a smaller
    /// period-scoped NormalizedMatchTime never precedes an earlier-period event.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldOrderByPeriodNumberFirst_WhenNormalizedMatchTimeIsPeriodScoped()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var query = new GetMatchEventsTimelineQuery(matchId);
        var baseTimestamp = DateTime.UtcNow;

        var period1Late = CreateRawEvent(Guid.NewGuid(), "Period 1 at 07:00", 1, baseTimestamp, TimeSpan.FromMinutes(7));
        var period2Early = CreateRawEvent(Guid.NewGuid(), "Period 2 at 00:30", 2, baseTimestamp.AddMinutes(-30), TimeSpan.FromSeconds(30));
        var period3Early = CreateRawEvent(Guid.NewGuid(), "Period 3 at 00:10", 3, baseTimestamp.AddMinutes(-60), TimeSpan.FromSeconds(10));

        _gameEventRepositoryMock
            .Setup(r => r.GetMatchEventsAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync([period3Early, period2Early, period1Late]);

        // Act
        var result = (await _handler.Handle(query, CancellationToken.None)).ToList();

        // Assert
        result.Select(e => e.EventName).Should().Equal("Period 1 at 07:00", "Period 2 at 00:30", "Period 3 at 00:10");
    }

    /// <summary>
    /// Verifies that within each period events are sorted by NormalizedMatchTime with null values last,
    /// and that a null-time event of an earlier period still precedes timed events of a later period.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldPlaceNullNormalizedMatchTimeLastWithinPeriod_WhenMultiplePeriodsExist()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var query = new GetMatchEventsTimelineQuery(matchId);
        var baseTimestamp = DateTime.UtcNow;

        var period1Timed = CreateRawEvent(Guid.NewGuid(), "P1 Timed", 1, baseTimestamp.AddSeconds(10), TimeSpan.FromMinutes(5));
        var period1Null = CreateRawEvent(Guid.NewGuid(), "P1 Null", 1, baseTimestamp) with { NormalizedMatchTime = null };
        var period2Timed = CreateRawEvent(Guid.NewGuid(), "P2 Timed", 2, baseTimestamp.AddSeconds(20), TimeSpan.FromSeconds(15));
        var period2Null = CreateRawEvent(Guid.NewGuid(), "P2 Null", 2, baseTimestamp.AddSeconds(5)) with { NormalizedMatchTime = null };

        _gameEventRepositoryMock
            .Setup(r => r.GetMatchEventsAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync([period2Null, period2Timed, period1Null, period1Timed]);

        // Act
        var result = (await _handler.Handle(query, CancellationToken.None)).ToList();

        // Assert
        result.Select(e => e.EventName).Should().Equal("P1 Timed", "P1 Null", "P2 Timed", "P2 Null");
    }

    /// <summary>
    /// Verifies that EventTimestamp breaks ties only among events sharing both PeriodNumber and NormalizedMatchTime,
    /// and never overrides the period ordering.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldTieBreakByEventTimestampWithinPeriod_WhenNormalizedMatchTimeIsEqualAcrossPeriods()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var query = new GetMatchEventsTimelineQuery(matchId);
        var sharedTime = TimeSpan.FromMinutes(3);
        var baseTimestamp = DateTime.UtcNow;

        // Period 2 events have EARLIER timestamps than period 1 events to prove period ordering wins.
        var period1Second = CreateRawEvent(Guid.NewGuid(), "P1 Second", 1, baseTimestamp.AddSeconds(30), sharedTime);
        var period1First = CreateRawEvent(Guid.NewGuid(), "P1 First", 1, baseTimestamp.AddSeconds(10), sharedTime);
        var period2Second = CreateRawEvent(Guid.NewGuid(), "P2 Second", 2, baseTimestamp.AddSeconds(-10), sharedTime);
        var period2First = CreateRawEvent(Guid.NewGuid(), "P2 First", 2, baseTimestamp.AddSeconds(-20), sharedTime);

        _gameEventRepositoryMock
            .Setup(r => r.GetMatchEventsAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync([period2Second, period1Second, period2First, period1First]);

        // Act
        var result = (await _handler.Handle(query, CancellationToken.None)).ToList();

        // Assert
        result.Select(e => e.EventName).Should().Equal("P1 First", "P1 Second", "P2 First", "P2 Second");
    }

    /// <summary>
    /// Verifies that events with identical NormalizedMatchTime are sorted by EventTimestamp (tie-breaker).
    /// </summary>
    [Fact]
    public async Task Handle_ShouldSortByTimestamp_WhenNormalizedMatchTimeIsIdentical()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var query = new GetMatchEventsTimelineQuery(matchId);
        var sharedTime = TimeSpan.FromMinutes(20);
        var baseTimestamp = DateTime.UtcNow;

        // Create two events with identical match minute but different actual timestamps
        var event1 = CreateRawEvent(Guid.NewGuid(), "Yellow Card", 1);
        event1 = event1 with { NormalizedMatchTime = sharedTime, EventTimestamp = baseTimestamp.AddSeconds(30) };

        var event2 = CreateRawEvent(Guid.NewGuid(), "Goal", 1);
        event2 = event2 with { NormalizedMatchTime = sharedTime, EventTimestamp = baseTimestamp };

        var rawEvents = new List<GameEventProjection> { event1, event2 };

        _gameEventRepositoryMock
            .Setup(r => r.GetMatchEventsAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(rawEvents);

        // Act
        var result = (await _handler.Handle(query, CancellationToken.None)).ToList();

        // Assert
        result.Should().HaveCount(2);
        // Event 2 should be first because its EventTimestamp is earlier
        result[0].EventName.Should().Be("Goal");
        result[1].EventName.Should().Be("Yellow Card");
        result[0].EventTimestamp.Should().BeBefore(result[1].EventTimestamp);
    }

    /// <summary>
    /// Verifies that events with null NormalizedMatchTime are placed at the end of the timeline
    /// and are internally sorted by their EventTimestamp (tie-breaker logic).
    /// </summary>
    [Fact]
    public async Task Handle_ShouldPlaceEventsWithNullNormalizedMatchTimeAtEnd()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var query = new GetMatchEventsTimelineQuery(matchId);
        var baseTimestamp = DateTime.UtcNow;

        // 1. Event with a valid match time (should appear first in the result)
        var timedEvent = CreateRawEvent(
            id: Guid.NewGuid(),
            name: "Timed Event",
            period: 1,
            eventTimestamp: baseTimestamp.AddMinutes(5),
            normalizedMatchTime: TimeSpan.FromMinutes(10));

        // 2. First event with null NormalizedMatchTime (earlier timestamp)
        var nullTimeEvent1 = CreateRawEvent(
            id: Guid.NewGuid(),
            name: "Pre-Match Event",
            period: 1,
            eventTimestamp: baseTimestamp)
            with
        { NormalizedMatchTime = null };

        // 3. Second event with null NormalizedMatchTime (later timestamp)
        var nullTimeEvent2 = CreateRawEvent(
            id: Guid.NewGuid(),
            name: "Another Null Time Event",
            period: 1,
            eventTimestamp: baseTimestamp.AddSeconds(30))
            with
        { NormalizedMatchTime = null };

        // Provide events in non-chronological order to test the handler's sorting capability
        var rawEvents = new List<GameEventProjection> { nullTimeEvent2, timedEvent, nullTimeEvent1 };

        _gameEventRepositoryMock
            .Setup(r => r.GetMatchEventsAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(rawEvents);

        // Act
        var result = (await _handler.Handle(query, CancellationToken.None)).ToList();

        // Assert
        result.Should().HaveCount(3);

        // Index 0: Timed event (10m)
        result[0].EventName.Should().Be("Timed Event");

        // Index 1: First null event (base timestamp)
        result[1].EventName.Should().Be("Pre-Match Event");
        result[1].NormalizedMatchTime.Should().BeNull();

        // Index 2: Second null event (base timestamp + 30s)
        result[2].EventName.Should().Be("Another Null Time Event");
        result[2].NormalizedMatchTime.Should().BeNull();

        // Secondary sorting check
        result[1].EventTimestamp.Should().BeBefore(result[2].EventTimestamp);
    }

    /// <summary>
    /// Verifies that spatial field coordinates (LocationX, LocationY) and shot frame coordinates (ShotLocationX, ShotLocationY)
    /// are correctly mapped for each timeline event.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldMapSpatialAndShotCoordinatesCorrectly()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var query = new GetMatchEventsTimelineQuery(matchId);

        var event1 = CreateRawEvent(Guid.NewGuid(), "Shot", 1) with
        {
            LocationX = 12.34m,
            LocationY = 56.78m,
            ShotLocationX = 2.50m,
            ShotLocationY = 1.80m
        };
        var event2 = CreateRawEvent(Guid.NewGuid(), "Foul", 1) with
        {
            LocationX = null,
            LocationY = null,
            ShotLocationX = null,
            ShotLocationY = null
        };

        _gameEventRepositoryMock
            .Setup(r => r.GetMatchEventsAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync([event1, event2]);

        // Act
        var result = (await _handler.Handle(query, CancellationToken.None)).ToList();

        // Assert
        result.Should().HaveCount(2);

        var mappedEvent1 = result.First(e => e.Id == event1.Id);
        mappedEvent1.LocationX.Should().Be(12.34m);
        mappedEvent1.LocationY.Should().Be(56.78m);
        mappedEvent1.ShotLocationX.Should().Be(2.50m);
        mappedEvent1.ShotLocationY.Should().Be(1.80m);

        var mappedEvent2 = result.First(e => e.Id == event2.Id);
        mappedEvent2.LocationX.Should().BeNull();
        mappedEvent2.LocationY.Should().BeNull();
        mappedEvent2.ShotLocationX.Should().BeNull();
        mappedEvent2.ShotLocationY.Should().BeNull();
    }

    /// <summary>
    /// Helper method to create a GameEventProjection object with populated event data.
    /// Default values ensure backward compatibility with existing tests.
    /// </summary>
    private static GameEventProjection CreateRawEvent(
        Guid id,
        string name,
        int period,
        DateTime? eventTimestamp = null,
        TimeSpan? normalizedMatchTime = null,
        decimal? locationX = null,
        decimal? locationY = null,
        decimal? shotLocationX = null,
        decimal? shotLocationY = null,
        int score = 0)
    {
        return new GameEventProjection
        (
            Id: id,
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            EventName: name,
            IsPositive: true,
            Score: score,
            FoulImpact: FoulImpact.None,
            PenaltyDurationSeconds: null,
            PeriodNumber: period,
            EventTimestamp: eventTimestamp ?? DateTime.UtcNow,
            NormalizedMatchTime: normalizedMatchTime ?? TimeSpan.FromMinutes(20),
            IsLeadToGoal: false,
            LocationX: locationX,
            LocationY: locationY,
            ShotLocationX: shotLocationX,
            ShotLocationY: shotLocationY,
            PlayerName: "Player Name",
            PlayerNumber: 7,
            TeamId: Guid.NewGuid(),
            TeamName: "Team Name"
        );
    }

    /// <summary>
    /// Verifies that the protocol lock and the video timecode of each event are mapped into the timeline.
    /// </summary>
    [Fact]
    public async Task Handle_Should_MapLockAndVideoTimecode_When_EventsCarryThem()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var lockedEvent = CreateRawEvent(Guid.NewGuid(), "Goal", 1) with { IsNormalizedTimeLocked = true, VideoTimeSec = 75.5 };
        var liveEvent = CreateRawEvent(Guid.NewGuid(), "Steal", 1);

        _gameEventRepositoryMock
            .Setup(r => r.GetMatchEventsAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync([lockedEvent, liveEvent]);

        // Act
        var result = (await _handler.Handle(new GetMatchEventsTimelineQuery(matchId), CancellationToken.None)).ToList();

        // Assert
        result.Single(e => e.Id == lockedEvent.Id).Should().Match<GameEventResponse>(e => e.IsNormalizedTimeLocked && e.VideoTimeSec == 75.5);
        result.Single(e => e.Id == liveEvent.Id).Should().Match<GameEventResponse>(e => !e.IsNormalizedTimeLocked && e.VideoTimeSec == null);
    }
}