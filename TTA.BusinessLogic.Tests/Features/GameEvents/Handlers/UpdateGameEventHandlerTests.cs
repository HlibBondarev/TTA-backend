using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using Npgsql;
using TTA.BusinessLogic.Features.GameEvents.Commands;
using TTA.BusinessLogic.Features.GameEvents.Handlers;
using TTA.Common.Exceptions;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;
using TTA.DataAccess.Repository.Projections;

namespace TTA.BusinessLogic.Tests.Features.GameEvents.Handlers;

/// <summary>
/// Unit tests for the <see cref="UpdateGameEventHandler"/> class.
/// Ensures validation logic (including cross-match and cross-team guards), repository interaction,
/// and exception mapping match the handler implementation.
/// </summary>
public class UpdateGameEventHandlerTests
{
    private readonly Mock<IGameEventRepository> _gameEventRepositoryMock;
    private readonly Mock<IMatchLineupRepository> _matchLineupRepositoryMock;
    private readonly Mock<ILogger<UpdateGameEventHandler>> _loggerMock;
    private readonly UpdateGameEventHandler _handler;

    /// <summary>
    /// Initializes a new instance of the <see cref="UpdateGameEventHandlerTests"/> class.
    /// </summary>
    public UpdateGameEventHandlerTests()
    {
        _gameEventRepositoryMock = new Mock<IGameEventRepository>();
        _matchLineupRepositoryMock = new Mock<IMatchLineupRepository>();
        _loggerMock = new Mock<ILogger<UpdateGameEventHandler>>();

        _handler = new UpdateGameEventHandler(
            _gameEventRepositoryMock.Object,
            _matchLineupRepositoryMock.Object,
            _loggerMock.Object);
    }

    /// <summary>
    /// Verifies that the handler successfully updates a game event when the data is valid
    /// and the player belongs to the correct match, persisting it within the match scope.
    /// </summary>
    [Fact]
    public async Task Handle_Should_UpdateEvent_When_DataIsValid()
    {
        // Arrange
        var command = CreateCommand();
        var existingEvent = ArrangeExistingEvent(command, command.MatchLineupId);
        ArrangeMatchLineups(command.MatchId, (command.MatchLineupId, Guid.NewGuid()));
        ArrangeUpsertReturns(command.MatchId, existingEvent);

        // Act
        var result = await _handler.Handle(command, CancellationToken.None);

        // Assert
        result.Should().Be(command.Id);
        _gameEventRepositoryMock.Verify(r => r.UpsertAsync(
            command.MatchId,
            It.Is<IEnumerable<GameEvent>>(events =>
                events.Count() == 1 &&
                events.Single().Id == command.Id &&
                events.Single().MatchLineupId == command.MatchLineupId &&
                events.Single().EventDefinitionId == command.EventDefinitionId),
            It.IsAny<Guid?>(),
            It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that a <see cref="NotFoundException"/> is thrown with the correct message
    /// when the event ID does not exist in the database.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_NotFoundException_When_EventDoesNotExist()
    {
        // Arrange
        var command = CreateCommand();

        _gameEventRepositoryMock
            .Setup(r => r.GetByIdAsync(command.Id, It.IsAny<CancellationToken>()))
            .ReturnsAsync((GameEvent?)null);

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<NotFoundException>()
            .WithMessage($"Game event with ID {command.Id} was not found.");
    }

    /// <summary>
    /// Verifies that an event whose original lineup entry belongs to another match cannot be hijacked
    /// into the target match, even when the new lineup entry is valid.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_ConflictException_When_ExistingEventBelongsToAnotherMatch()
    {
        // Arrange
        var command = CreateCommand();
        var foreignLineupId = Guid.NewGuid();
        ArrangeExistingEvent(command, foreignLineupId);
        ArrangeMatchLineups(command.MatchId, (command.MatchLineupId, Guid.NewGuid()));

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ConflictException>()
            .WithMessage("The game event does not belong to this match.");
        VerifyUpsertNeverCalled();
    }

    /// <summary>
    /// Verifies that a <see cref="NotFoundException"/> is thrown when the new lineup entry does not exist.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_NotFoundException_When_LineupDoesNotExist()
    {
        // Arrange
        var command = CreateCommand();
        var originalLineupId = Guid.NewGuid();
        ArrangeExistingEvent(command, originalLineupId);
        ArrangeMatchLineups(command.MatchId, (originalLineupId, Guid.NewGuid()));

        _matchLineupRepositoryMock
            .Setup(r => r.GetByIdAsync(command.MatchLineupId, It.IsAny<CancellationToken>()))
            .ReturnsAsync((MatchLineup?)null);

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<NotFoundException>()
            .WithMessage($"Match lineup with ID {command.MatchLineupId} was not found.");
        VerifyUpsertNeverCalled();
    }

    /// <summary>
    /// Verifies that a <see cref="ConflictException"/> is thrown when the lineup entry
    /// is not part of the specified match protocol.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_ConflictException_When_PlayerNotInMatch()
    {
        // Arrange
        var command = CreateCommand();
        var originalLineupId = Guid.NewGuid();
        ArrangeExistingEvent(command, originalLineupId);
        ArrangeMatchLineups(command.MatchId, (originalLineupId, Guid.NewGuid()));

        _matchLineupRepositoryMock
            .Setup(r => r.GetByIdAsync(command.MatchLineupId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(new MatchLineup { Id = command.MatchLineupId, MatchId = Guid.NewGuid() });

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ConflictException>()
            .WithMessage("The selected player is not part of this match's protocol.");
        VerifyUpsertNeverCalled();
    }

    /// <summary>
    /// Verifies that a team-scoped update succeeds when both the original and the new lineup entry belong to the team,
    /// and that the team scope is forwarded to the repository so the SQL guard enforces it atomically.
    /// </summary>
    [Fact]
    public async Task Handle_Should_UpdateEvent_When_TeamScopeMatchesBothLineups()
    {
        // Arrange
        var teamId = Guid.NewGuid();
        var originalLineupId = Guid.NewGuid();
        var command = CreateCommand() with { TeamId = teamId };
        var existingEvent = ArrangeExistingEvent(command, originalLineupId);
        ArrangeMatchLineups(command.MatchId, (originalLineupId, teamId), (command.MatchLineupId, teamId));
        ArrangeUpsertReturns(command.MatchId, existingEvent);

        // Act
        var result = await _handler.Handle(command, CancellationToken.None);

        // Assert
        result.Should().Be(command.Id);
        _gameEventRepositoryMock.Verify(r => r.UpsertAsync(
            command.MatchId,
            It.IsAny<IEnumerable<GameEvent>>(),
            teamId,
            It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that a team-scoped update is forbidden when the event currently belongs to the other team of the match.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_ForbiddenException_When_ExistingEventBelongsToAnotherTeam()
    {
        // Arrange
        var teamId = Guid.NewGuid();
        var originalLineupId = Guid.NewGuid();
        var command = CreateCommand() with { TeamId = teamId };
        ArrangeExistingEvent(command, originalLineupId);
        ArrangeMatchLineups(command.MatchId, (originalLineupId, Guid.NewGuid()), (command.MatchLineupId, teamId));

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ForbiddenException>();
        VerifyUpsertNeverCalled();
    }

    /// <summary>
    /// Verifies that a team-scoped update is forbidden when the new lineup entry belongs to the other team of the match.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_ForbiddenException_When_NewLineupBelongsToAnotherTeam()
    {
        // Arrange
        var teamId = Guid.NewGuid();
        var originalLineupId = Guid.NewGuid();
        var command = CreateCommand() with { TeamId = teamId };
        ArrangeExistingEvent(command, originalLineupId);
        ArrangeMatchLineups(command.MatchId, (originalLineupId, teamId), (command.MatchLineupId, Guid.NewGuid()));

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ForbiddenException>();
        VerifyUpsertNeverCalled();
    }

    /// <summary>
    /// Verifies that a <see cref="PostgresException"/> is caught and rethrown as <see cref="ConflictException"/>
    /// for foreign key violations (SQL State 23503).
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_ConflictException_On_Postgres_ForeignKey_Violation()
    {
        // Arrange
        var command = CreateCommand();
        ArrangeExistingEvent(command, command.MatchLineupId);
        ArrangeMatchLineups(command.MatchId, (command.MatchLineupId, Guid.NewGuid()));
        ArrangeUpsertThrows(new PostgresException("FK Violation", "ERROR", "ERROR", "23503"));

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ConflictException>()
            .WithMessage("Related record (Event Definition or Match Lineup) no longer exists.");
    }

    /// <summary>
    /// Verifies that a <see cref="ConflictException"/> is thrown when a database business rule (P0001)
    /// is violated during the update (for example, the SQL cross-match guard).
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_ConflictException_On_Postgres_BusinessRule_Violation()
    {
        // Arrange
        var command = CreateCommand();
        ArrangeExistingEvent(command, command.MatchLineupId);
        ArrangeMatchLineups(command.MatchId, (command.MatchLineupId, Guid.NewGuid()));
        ArrangeUpsertThrows(new PostgresException("Business rule violation", "ERROR", "ERROR", "P0001"));

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ConflictException>();
    }

    /// <summary>
    /// Verifies that a <see cref="NotFoundException"/> is thrown when UpsertAsync returns an empty result set.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_NotFoundException_When_UpsertAsyncReturnsEmpty()
    {
        // Arrange
        var command = CreateCommand();
        ArrangeExistingEvent(command, command.MatchLineupId);
        ArrangeMatchLineups(command.MatchId, (command.MatchLineupId, Guid.NewGuid()));

        _gameEventRepositoryMock
            .Setup(r => r.UpsertAsync(command.MatchId, It.IsAny<IEnumerable<GameEvent>>(), It.IsAny<Guid?>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync([]);

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<NotFoundException>()
            .WithMessage($"Game event with ID {command.Id} was not found.");
    }

    /// <summary>
    /// Verifies that the handler updates LocationX and LocationY coordinates on the existing domain model.
    /// </summary>
    [Fact]
    public async Task Handle_Should_UpdateCoordinates_When_CoordinatesProvidedInCommand()
    {
        // Arrange
        var command = CreateCommand() with { LocationX = 10.00m, LocationY = 20.00m };
        var existingEvent = ArrangeExistingEvent(command, command.MatchLineupId);
        ArrangeMatchLineups(command.MatchId, (command.MatchLineupId, Guid.NewGuid()));
        ArrangeUpsertReturns(command.MatchId, existingEvent);

        // Act
        await _handler.Handle(command, CancellationToken.None);

        // Assert
        _gameEventRepositoryMock.Verify(r => r.UpsertAsync(
            command.MatchId,
            It.Is<IEnumerable<GameEvent>>(events =>
                events.Single().LocationX == 10.00m &&
                events.Single().LocationY == 20.00m),
            It.IsAny<Guid?>(),
            It.IsAny<CancellationToken>()),
            Times.Once);
    }

    /// <summary>
    /// Helper method to create a valid <see cref="UpdateGameEventCommand"/> for testing.
    /// </summary>
    /// <returns>A populated command instance.</returns>
    private static UpdateGameEventCommand CreateCommand()
    {
        return new UpdateGameEventCommand(
            Id: Guid.NewGuid(),
            MatchId: Guid.NewGuid(),
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            IsLeadToGoal: false);
    }

    /// <summary>
    /// Arranges the existing game event returned by the repository.
    /// </summary>
    /// <param name="command">The update command.</param>
    /// <param name="originalLineupId">The lineup entry the existing event currently references.</param>
    /// <returns>The arranged existing event.</returns>
    private GameEvent ArrangeExistingEvent(UpdateGameEventCommand command, Guid originalLineupId)
    {
        var existingEvent = new GameEvent { Id = command.Id, MatchLineupId = originalLineupId };

        _gameEventRepositoryMock
            .Setup(r => r.GetByIdAsync(command.Id, It.IsAny<CancellationToken>()))
            .ReturnsAsync(existingEvent);

        return existingEvent;
    }

    /// <summary>
    /// Arranges the lineup protocol of the target match.
    /// </summary>
    /// <param name="matchId">The target match identifier.</param>
    /// <param name="lineups">The lineup entries of the match with their team identifiers.</param>
    private void ArrangeMatchLineups(Guid matchId, params (Guid LineupId, Guid TeamId)[] lineups)
    {
        var projections = lineups
            .Select(l => new MatchLineupProjection(l.LineupId, matchId, l.TeamId, Guid.NewGuid(), "John", "Doe", 1, Guid.NewGuid(), "Field"))
            .ToList();

        _matchLineupRepositoryMock
            .Setup(r => r.GetMatchLineupsAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(projections);
    }

    /// <summary>
    /// Arranges a successful upsert returning the given event.
    /// </summary>
    /// <param name="matchId">The expected match scope of the upsert.</param>
    /// <param name="updatedEvent">The event returned by the upsert.</param>
    private void ArrangeUpsertReturns(Guid matchId, GameEvent updatedEvent)
    {
        _gameEventRepositoryMock
            .Setup(r => r.UpsertAsync(matchId, It.IsAny<IEnumerable<GameEvent>>(), It.IsAny<Guid?>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync([updatedEvent]);
    }

    /// <summary>
    /// Arranges an upsert failing with the given database exception.
    /// </summary>
    /// <param name="exception">The exception thrown by the upsert.</param>
    private void ArrangeUpsertThrows(PostgresException exception)
    {
        _gameEventRepositoryMock
            .Setup(r => r.UpsertAsync(It.IsAny<Guid>(), It.IsAny<IEnumerable<GameEvent>>(), It.IsAny<Guid?>(), It.IsAny<CancellationToken>()))
            .ThrowsAsync(exception);
    }

    /// <summary>
    /// Verifies that no upsert was attempted.
    /// </summary>
    private void VerifyUpsertNeverCalled()
        => _gameEventRepositoryMock.Verify(
            r => r.UpsertAsync(It.IsAny<Guid>(), It.IsAny<IEnumerable<GameEvent>>(), It.IsAny<Guid?>(), It.IsAny<CancellationToken>()),
            Times.Never);

    /// <summary>
    /// Verifies that an update that omits the video timecode, the clean time and its lock keeps the stored values,
    /// so clients that do not know these fields never erase protocol data.
    /// </summary>
    [Fact]
    public async Task Handle_Should_PreserveVideoTimecodeAndLock_When_CommandOmitsThem()
    {
        // Arrange
        var command = CreateCommand();
        var existingEvent = ArrangeLockedEvent(command);

        // Act
        await _handler.Handle(command, CancellationToken.None);

        // Assert
        existingEvent.VideoTimeSec.Should().Be(100.5);
        existingEvent.NormalizedMatchTime.Should().Be(TimeSpan.FromSeconds(90));
        existingEvent.IsNormalizedTimeLocked.Should().BeTrue();
        VerifyUpsertedOnce(command.MatchId, existingEvent);
    }

    /// <summary>
    /// Verifies that provided video timecode, clean time and lock values replace the stored ones, including an explicit unlock.
    /// </summary>
    [Fact]
    public async Task Handle_Should_ReplaceVideoTimecodeAndLock_When_CommandProvidesThem()
    {
        // Arrange
        var command = CreateCommand() with
        {
            VideoTimeSec = 0,
            NormalizedMatchTime = TimeSpan.Zero,
            IsNormalizedTimeLocked = false
        };
        var existingEvent = ArrangeLockedEvent(command);

        // Act
        await _handler.Handle(command, CancellationToken.None);

        // Assert
        existingEvent.VideoTimeSec.Should().Be(0);
        existingEvent.NormalizedMatchTime.Should().Be(TimeSpan.Zero);
        existingEvent.IsNormalizedTimeLocked.Should().BeFalse();
        VerifyUpsertedOnce(command.MatchId, existingEvent);
    }

    /// <summary>
    /// Arranges a valid update of a stored protocol-locked event that has a video timecode.
    /// </summary>
    /// <param name="command">The update command.</param>
    /// <returns>The arranged existing event.</returns>
    private GameEvent ArrangeLockedEvent(UpdateGameEventCommand command)
    {
        var existingEvent = ArrangeExistingEvent(command, command.MatchLineupId);
        existingEvent.VideoTimeSec = 100.5;
        existingEvent.NormalizedMatchTime = TimeSpan.FromSeconds(90);
        existingEvent.IsNormalizedTimeLocked = true;
        ArrangeMatchLineups(command.MatchId, (command.MatchLineupId, Guid.NewGuid()));
        ArrangeUpsertReturns(command.MatchId, existingEvent);

        return existingEvent;
    }

    /// <summary>
    /// Verifies that exactly the given event was persisted once within the match scope.
    /// </summary>
    /// <param name="matchId">The target match identifier.</param>
    /// <param name="gameEvent">The expected persisted event.</param>
    private void VerifyUpsertedOnce(Guid matchId, GameEvent gameEvent)
        => _gameEventRepositoryMock.Verify(r => r.UpsertAsync(
            matchId,
            It.Is<IEnumerable<GameEvent>>(events => ReferenceEquals(events.Single(), gameEvent)),
            It.IsAny<Guid?>(),
            It.IsAny<CancellationToken>()), Times.Once);
}
