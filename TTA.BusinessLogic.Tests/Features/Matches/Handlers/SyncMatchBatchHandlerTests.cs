using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using Npgsql;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.Matches.Commands;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.Matches.Handlers;
using TTA.BusinessLogic.Features.PlayerPresences.DTOs;
using TTA.BusinessLogic.Features.TimeAnchors.DTOs;
using TTA.Common.Exceptions;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;
using TTA.DataAccess.Repository.Projections;
using Match = TTA.DataAccess.Models.Match;


namespace TTA.BusinessLogic.Tests.Features.Matches.Handlers;

/// <summary>
/// Unit tests for the <see cref="SyncMatchBatchHandler"/> class.
/// </summary>
public class SyncMatchBatchHandlerTests
{
    private readonly Mock<IMatchRepository> _matchRepositoryMock;
    private readonly Mock<ILogger<SyncMatchBatchHandler>> _loggerMock;
    private readonly SyncMatchBatchHandler _handler;

    private static readonly Guid HomeTeamId = Guid.NewGuid();
    private static readonly Guid GuestTeamId = Guid.NewGuid();

    /// <summary>
    /// Initializes a new instance of the <see cref="SyncMatchBatchHandlerTests"/> class.
    /// </summary>
    public SyncMatchBatchHandlerTests()
    {
        _matchRepositoryMock = new Mock<IMatchRepository>();
        _loggerMock = new Mock<ILogger<SyncMatchBatchHandler>>();

        _handler = new SyncMatchBatchHandler(
            _matchRepositoryMock.Object,
            _loggerMock.Object);
    }

    /// <summary>
    /// Verifies that the handler successfully processes batch synchronization when the match exists and data is valid.
    /// Also verifies mapping of spatial and shot coordinates in event batch items.
    /// </summary>
    [Fact]
    public async Task Handle_Should_SyncBatch_When_MatchExists_And_DataIsValid()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var match = new Match { Id = matchId, HomeTeamId = HomeTeamId, GuestTeamId = GuestTeamId };

        var eventReq = new CreateGameEventRequest(
            Id: Guid.NewGuid(),
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            EventTimestamp: DateTime.UtcNow,
            IsLeadToGoal: false,
            LocationX: 12.34m,
            LocationY: 56.78m,
            ShotLocationX: 4.50m,
            ShotLocationY: 2.25m);

        var anchorReq = new CreateTimeAnchorRequest(
            Id: Guid.NewGuid(),
            TeamId: GuestTeamId,
            PeriodNumber: 1,
            Type: TimeAnchorType.PeriodStart,
            Timestamp: DateTime.UtcNow);

        var presenceReq = new CreatePlayerPresenceRequest(
            Id: Guid.NewGuid(),
            MatchLineupId: Guid.NewGuid(),
            PeriodNumber: 1,
            TimeIn: DateTime.UtcNow,
            TimeOut: null);

        var batchRequest = new MatchSyncBatchRequest(
            Events: [eventReq],
            Anchors: [anchorReq],
            Presences: [presenceReq]);

        var command = new SyncMatchBatchCommand(matchId, batchRequest);

        var projection = new MatchSyncBatchProjection(
            syncedEventIds: [eventReq.Id],
            syncedAnchorIds: [anchorReq.Id],
            syncedPresenceIds: [presenceReq.Id]);

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(match);

        _matchRepositoryMock
            .Setup(r => r.SyncMatchBatchAsync(
                matchId,
                It.Is<IEnumerable<GameEvent>>(events =>
                    events.Single().ShotLocationX == 4.50m &&
                    events.Single().ShotLocationY == 2.25m &&
                    events.Single().LocationX == 12.34m &&
                    events.Single().LocationY == 56.78m),
                It.Is<IEnumerable<TimeAnchor>>(anchors =>
                    anchors.Single().Id == anchorReq.Id &&
                    anchors.Single().MatchId == matchId &&
                    anchors.Single().TeamId == GuestTeamId),
                It.IsAny<IEnumerable<PlayerPresence>>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(projection);

        // Act
        var result = await _handler.Handle(command, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        result.MatchId.Should().Be(matchId);
        result.SyncedEventIds.Should().ContainSingle().Which.Should().Be(eventReq.Id);
        result.SyncedAnchorIds.Should().ContainSingle().Which.Should().Be(anchorReq.Id);
        result.SyncedPresenceIds.Should().ContainSingle().Which.Should().Be(presenceReq.Id);

        _matchRepositoryMock.Verify(r => r.SyncMatchBatchAsync(
            matchId,
            It.IsAny<IEnumerable<GameEvent>>(),
            It.IsAny<IEnumerable<TimeAnchor>>(),
            It.IsAny<IEnumerable<PlayerPresence>>(),
            It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that the handler throws a <see cref="NotFoundException"/> when the target match is missing.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_NotFoundException_When_MatchNotFound()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var command = new SyncMatchBatchCommand(
            matchId,
            new MatchSyncBatchRequest([], [], []));

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync((Match?)null);

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<NotFoundException>()
            .WithMessage($"Match with ID {matchId} was not found.");

        _matchRepositoryMock.Verify(r => r.SyncMatchBatchAsync(
            It.IsAny<Guid>(),
            It.IsAny<IEnumerable<GameEvent>>(),
            It.IsAny<IEnumerable<TimeAnchor>>(),
            It.IsAny<IEnumerable<PlayerPresence>>(),
            It.IsAny<CancellationToken>()), Times.Never);
    }

    /// <summary>
    /// Verifies that a <see cref="ConflictException"/> is thrown when a PostgreSQL foreign key violation (23503) occurs during execution.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_ConflictException_On_Postgres_ForeignKey_Violation()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var match = new Match { Id = matchId, HomeTeamId = HomeTeamId, GuestTeamId = GuestTeamId };
        var command = new SyncMatchBatchCommand(matchId, new MatchSyncBatchRequest([], [], []));
        var pgException = new PostgresException("FK Violation", "ERROR", "ERROR", "23503");

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(match);

        _matchRepositoryMock
            .Setup(r => r.SyncMatchBatchAsync(
                matchId,
                It.IsAny<IEnumerable<GameEvent>>(),
                It.IsAny<IEnumerable<TimeAnchor>>(),
                It.IsAny<IEnumerable<PlayerPresence>>(),
                It.IsAny<CancellationToken>()))
            .ThrowsAsync(pgException);

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ConflictException>()
            .WithMessage("One or more referenced records (Match Lineup, Event Definition, or Match) no longer exist.");
    }

    /// <summary>
    /// Verifies that a <see cref="ConflictException"/> is thrown when a PostgreSQL check constraint violation (23514) occurs.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_ConflictException_On_Postgres_CheckConstraint_Violation()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var match = new Match { Id = matchId, HomeTeamId = HomeTeamId, GuestTeamId = GuestTeamId };
        var command = new SyncMatchBatchCommand(matchId, new MatchSyncBatchRequest([], [], []));
        var pgException = new PostgresException("Check Violation", "ERROR", "ERROR", "23514");

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(match);

        _matchRepositoryMock
            .Setup(r => r.SyncMatchBatchAsync(
                matchId,
                It.IsAny<IEnumerable<GameEvent>>(),
                It.IsAny<IEnumerable<TimeAnchor>>(),
                It.IsAny<IEnumerable<PlayerPresence>>(),
                It.IsAny<CancellationToken>()))
            .ThrowsAsync(pgException);

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ConflictException>()
            .WithMessage("One or more entities violate database constraints (e.g., TimeOut earlier than TimeIn).");
    }

    /// <summary>
    /// Verifies that a <see cref="ConflictException"/> is thrown when a custom database business rule violation (P0001) occurs.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_ConflictException_On_Postgres_P0001_BusinessRule_Violation()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var match = new Match { Id = matchId, HomeTeamId = HomeTeamId, GuestTeamId = GuestTeamId };
        var command = new SyncMatchBatchCommand(matchId, new MatchSyncBatchRequest([], [], []));
        var pgException = new PostgresException("Match is already finalized.", "ERROR", "ERROR", "P0001");

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(match);

        _matchRepositoryMock
            .Setup(r => r.SyncMatchBatchAsync(
                matchId,
                It.IsAny<IEnumerable<GameEvent>>(),
                It.IsAny<IEnumerable<TimeAnchor>>(),
                It.IsAny<IEnumerable<PlayerPresence>>(),
                It.IsAny<CancellationToken>()))
            .ThrowsAsync(pgException);

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ConflictException>()
            .WithMessage("Match is already finalized.");
    }

    /// <summary>
    /// Verifies that an anchor referencing a team that does not participate in the match is rejected with a
    /// <see cref="ConflictException"/> before the batch reaches the repository.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowConflictException_WhenAnchorTeamDoesNotParticipateInMatch()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var foreignTeamId = Guid.NewGuid();
        var match = new Match { Id = matchId, HomeTeamId = HomeTeamId, GuestTeamId = GuestTeamId };
        var anchorReq = new CreateTimeAnchorRequest(Guid.NewGuid(), foreignTeamId, 1, TimeAnchorType.PeriodStart, DateTime.UtcNow);
        var command = new SyncMatchBatchCommand(matchId, new MatchSyncBatchRequest([], [anchorReq], []));

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(match);

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ConflictException>()
            .WithMessage($"*{foreignTeamId}*does not participate*");

        _matchRepositoryMock.Verify(r => r.SyncMatchBatchAsync(
            It.IsAny<Guid>(),
            It.IsAny<IEnumerable<GameEvent>>(),
            It.IsAny<IEnumerable<TimeAnchor>>(),
            It.IsAny<IEnumerable<PlayerPresence>>(),
            It.IsAny<CancellationToken>()), Times.Never);
    }

    /// <summary>
    /// Verifies that anchors of both participating teams are mapped with their own team perspective and forwarded in a single batch.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldForwardAnchorsOfBothTeams_WhenBothTeamsParticipate()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var match = new Match { Id = matchId, HomeTeamId = HomeTeamId, GuestTeamId = GuestTeamId };
        var homeAnchor = new CreateTimeAnchorRequest(Guid.NewGuid(), HomeTeamId, 1, TimeAnchorType.PeriodStart, DateTime.UtcNow.AddHours(-2));
        var guestAnchor = new CreateTimeAnchorRequest(Guid.NewGuid(), GuestTeamId, 1, TimeAnchorType.PeriodStart, DateTime.UtcNow);
        var command = new SyncMatchBatchCommand(matchId, new MatchSyncBatchRequest([], [homeAnchor, guestAnchor], []));
        using var cts = new CancellationTokenSource();

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(match);

        _matchRepositoryMock
            .Setup(r => r.SyncMatchBatchAsync(
                matchId,
                It.IsAny<IEnumerable<GameEvent>>(),
                It.IsAny<IEnumerable<TimeAnchor>>(),
                It.IsAny<IEnumerable<PlayerPresence>>(),
                cts.Token))
            .ReturnsAsync(new MatchSyncBatchProjection([], [homeAnchor.Id, guestAnchor.Id], []));

        // Act
        var result = await _handler.Handle(command, cts.Token);

        // Assert
        result.SyncedAnchorIds.Should().BeEquivalentTo([homeAnchor.Id, guestAnchor.Id]);

        _matchRepositoryMock.Verify(r => r.SyncMatchBatchAsync(
            matchId,
            It.IsAny<IEnumerable<GameEvent>>(),
            It.Is<IEnumerable<TimeAnchor>>(anchors =>
                anchors.Count() == 2 &&
                anchors.Single(a => a.Id == homeAnchor.Id).TeamId == HomeTeamId &&
                anchors.Single(a => a.Id == guestAnchor.Id).TeamId == GuestTeamId),
            It.IsAny<IEnumerable<PlayerPresence>>(),
            cts.Token), Times.Once);
    }

    /// <summary>
    /// Verifies that video timecodes and protocol-locked clean time of all batch items reach the repository.
    /// </summary>
    [Fact]
    public async Task Handle_Should_MapVideoTimecodesAndLockedTime_When_BatchCarriesThem()
    {
        // Arrange
        var match = new Match { Id = Guid.NewGuid(), HomeTeamId = HomeTeamId, GuestTeamId = GuestTeamId };
        var now = DateTime.UtcNow;
        var batchRequest = new MatchSyncBatchRequest(
            Events:
            [
                new CreateGameEventRequest(Guid.NewGuid(), Guid.NewGuid(), Guid.NewGuid(), 1, now, false,
                    VideoTimeSec: 70.5, NormalizedMatchTime: TimeSpan.FromSeconds(55), IsNormalizedTimeLocked: true)
            ],
            Anchors: [new CreateTimeAnchorRequest(Guid.NewGuid(), HomeTeamId, 1, TimeAnchorType.PeriodStart, now, VideoTimeSec: 3.5)],
            Presences: [new CreatePlayerPresenceRequest(Guid.NewGuid(), Guid.NewGuid(), 1, now, null, TimeInVideoSec: 3.5, TimeOutVideoSec: 90)]);

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(match.Id, It.IsAny<CancellationToken>()))
            .ReturnsAsync(match);

        _matchRepositoryMock
            .Setup(r => r.SyncMatchBatchAsync(
                match.Id,
                It.IsAny<IEnumerable<GameEvent>>(),
                It.IsAny<IEnumerable<TimeAnchor>>(),
                It.IsAny<IEnumerable<PlayerPresence>>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(new MatchSyncBatchProjection([], [], []));

        // Act
        await _handler.Handle(new SyncMatchBatchCommand(match.Id, batchRequest), CancellationToken.None);

        // Assert
        _matchRepositoryMock.Verify(r => r.SyncMatchBatchAsync(
            match.Id,
            It.Is<IEnumerable<GameEvent>>(events =>
                events.Single().VideoTimeSec == 70.5 &&
                events.Single().NormalizedMatchTime == TimeSpan.FromSeconds(55) &&
                events.Single().IsNormalizedTimeLocked),
            It.Is<IEnumerable<TimeAnchor>>(anchors => anchors.Single().VideoTimeSec == 3.5),
            It.Is<IEnumerable<PlayerPresence>>(presences =>
                presences.Single().TimeInVideoSec == 3.5 &&
                presences.Single().TimeOutVideoSec == 90),
            It.IsAny<CancellationToken>()), Times.Once);
    }
}
