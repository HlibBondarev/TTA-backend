using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using Npgsql;
using TTA.BusinessLogic.Features.PlayerPresences.Commands;
using TTA.BusinessLogic.Features.PlayerPresences.Handlers;
using TTA.Common.Exceptions;
using TTA.DataAccess.Repository.Api;
using TTA.DataAccess.Repository.Projections;
using Match = TTA.DataAccess.Models.Match;


namespace TTA.BusinessLogic.Tests.Features.PlayerPresences.Handlers;

/// <summary>
/// Unit tests for the <see cref="InitializePresenceHandler"/> class.
/// Ensures proper validation of match existence and lineup ownership, correct delegation of bulk insert operations,
/// and handling of database constraints.
/// </summary>
public class InitializePresenceHandlerTests
{
    private readonly Mock<IPlayerPresenceRepository> _playerPresenceRepositoryMock;
    private readonly Mock<IMatchRepository> _matchRepositoryMock;
    private readonly Mock<IMatchLineupRepository> _matchLineupRepositoryMock;
    private readonly Mock<ILogger<InitializePresenceHandler>> _loggerMock;
    private readonly InitializePresenceHandler _handler;

    /// <summary>
    /// Initializes a new instance of the <see cref="InitializePresenceHandlerTests"/> class.
    /// Sets up all required repository and logger mocks.
    /// </summary>
    public InitializePresenceHandlerTests()
    {
        _playerPresenceRepositoryMock = new Mock<IPlayerPresenceRepository>();
        _matchRepositoryMock = new Mock<IMatchRepository>();
        _matchLineupRepositoryMock = new Mock<IMatchLineupRepository>();
        _loggerMock = new Mock<ILogger<InitializePresenceHandler>>();

        _handler = new InitializePresenceHandler(
            _playerPresenceRepositoryMock.Object,
            _matchRepositoryMock.Object,
            _matchLineupRepositoryMock.Object,
            _loggerMock.Object);
    }

    /// <summary>
    /// Verifies that a valid initialization command is successfully processed
    /// and delegates the bulk operation to the repository within the match scope.
    /// </summary>
    [Fact]
    public async Task Handle_Should_InitializePresence_When_RequestIsValid()
    {
        // Arrange
        var presenceItems = new List<PlayerPresenceItem>
        {
            new(Guid.NewGuid(), Guid.NewGuid()),
            new(Guid.NewGuid(), Guid.NewGuid())
        };
        var expectedPresences = presenceItems.Select(x => (x.Id, x.MatchLineupId)).ToList();
        var timeIn = DateTime.UtcNow.AddMinutes(-10);
        var command = new InitializePresenceCommand(Guid.NewGuid(), 1, timeIn, presenceItems, TimeInVideoSec: 12.5);

        ArrangeMatch(command.MatchId);
        ArrangeMatchLineups(command.MatchId, presenceItems.Select(x => x.MatchLineupId).ToArray());

        _playerPresenceRepositoryMock
            .Setup(r => r.InitializePeriodPresenceAsync(
                command.MatchId,
                command.PeriodNumber,
                command.TimeIn,
                It.IsAny<IEnumerable<(Guid Id, Guid LineupId)>>(),
                It.IsAny<double?>(),
                It.IsAny<CancellationToken>()))
            .Returns(Task.CompletedTask);

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().NotThrowAsync();

        _matchRepositoryMock.Verify(r => r.GetByIdAsync(command.MatchId, It.IsAny<CancellationToken>()), Times.Once);
        _playerPresenceRepositoryMock.Verify(r => r.InitializePeriodPresenceAsync(
            command.MatchId,
            command.PeriodNumber,
            command.TimeIn,
            It.Is<IEnumerable<(Guid Id, Guid LineupId)>>(p => p.SequenceEqual(expectedPresences)),
            command.TimeInVideoSec,
            It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that a <see cref="NotFoundException"/> is thrown when the specified match does not exist.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_NotFoundException_When_MatchDoesNotExist()
    {
        // Arrange
        var presenceItems = new List<PlayerPresenceItem> { new(Guid.NewGuid(), Guid.NewGuid()) };
        var command = new InitializePresenceCommand(Guid.NewGuid(), 1, DateTime.UtcNow, presenceItems);

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(command.MatchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync((Match?)null);

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<NotFoundException>()
            .WithMessage($"Match with ID {command.MatchId} was not found.");

        // Ensure repository initialization logic is never called if match validation fails
        VerifyInitializeNeverCalled();
    }

    /// <summary>
    /// Verifies that lineup entries of another match are rejected with a <see cref="NotFoundException"/>
    /// before any presence is persisted (cross-match lineup injection).
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_NotFoundException_When_LineupBelongsToAnotherMatch()
    {
        // Arrange
        var ownLineupId = Guid.NewGuid();
        var foreignLineupId = Guid.NewGuid();
        var presenceItems = new List<PlayerPresenceItem>
        {
            new(Guid.NewGuid(), ownLineupId),
            new(Guid.NewGuid(), foreignLineupId)
        };
        var command = new InitializePresenceCommand(Guid.NewGuid(), 1, DateTime.UtcNow, presenceItems);

        ArrangeMatch(command.MatchId);
        ArrangeMatchLineups(command.MatchId, ownLineupId);

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<NotFoundException>()
            .WithMessage($"One or more specified player lineup IDs do not belong to Match {command.MatchId}.");
        VerifyInitializeNeverCalled();
    }

    /// <summary>
    /// Verifies that a <see cref="ConflictException"/> is thrown when a Postgres FOREIGN KEY constraint violation occurs
    /// during the bulk insert, indicating invalid lineup IDs.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_ConflictException_When_DatabaseThrowsForeignKeyViolation()
    {
        // Arrange
        var command = ArrangeValidCommand();
        ArrangeInitializeThrows(command, new PostgresException("FK constraint failed", "ERROR", "ERROR", "23503"));

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ConflictException>()
            .WithMessage("One or more provided player lineup IDs do not exist in the match protocol.");
    }

    /// <summary>
    /// Verifies that a <see cref="ConflictException"/> is thrown when the SQL cross-match guard (P0001) rejects the batch.
    /// </summary>
    [Fact]
    public async Task Handle_Should_Throw_ConflictException_When_DatabaseThrowsBusinessRuleViolation()
    {
        // Arrange
        var command = ArrangeValidCommand();
        ArrangeInitializeThrows(command, new PostgresException("Presence initialization references lineups outside match.", "ERROR", "ERROR", "P0001"));

        // Act
        var act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ConflictException>();
    }

    /// <summary>
    /// Arranges a valid single-item command whose match and lineup entry exist.
    /// </summary>
    /// <returns>The arranged command.</returns>
    private InitializePresenceCommand ArrangeValidCommand()
    {
        var lineupId = Guid.NewGuid();
        var command = new InitializePresenceCommand(Guid.NewGuid(), 1, DateTime.UtcNow, [new PlayerPresenceItem(Guid.NewGuid(), lineupId)]);

        ArrangeMatch(command.MatchId);
        ArrangeMatchLineups(command.MatchId, lineupId);

        return command;
    }

    /// <summary>
    /// Arranges the target match lookup.
    /// </summary>
    /// <param name="matchId">The match identifier.</param>
    private void ArrangeMatch(Guid matchId)
        => _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(new Match { Id = matchId });

    /// <summary>
    /// Arranges the lineup protocol of the target match.
    /// </summary>
    /// <param name="matchId">The match identifier.</param>
    /// <param name="lineupIds">The lineup entries belonging to the match.</param>
    private void ArrangeMatchLineups(Guid matchId, params Guid[] lineupIds)
        => _matchLineupRepositoryMock
            .Setup(r => r.GetMatchLineupsAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(lineupIds
                .Select(id => new MatchLineupProjection(id, matchId, Guid.NewGuid(), Guid.NewGuid(), "John", "Doe", 1, Guid.NewGuid(), "Field"))
                .ToList());

    /// <summary>
    /// Arranges the bulk initialization to fail with the given database exception.
    /// </summary>
    /// <param name="command">The command being handled.</param>
    /// <param name="exception">The exception to throw.</param>
    private void ArrangeInitializeThrows(InitializePresenceCommand command, PostgresException exception)
        => _playerPresenceRepositoryMock
            .Setup(r => r.InitializePeriodPresenceAsync(
                command.MatchId,
                command.PeriodNumber,
                command.TimeIn,
                It.IsAny<IEnumerable<(Guid Id, Guid LineupId)>>(),
                It.IsAny<double?>(),
                It.IsAny<CancellationToken>()))
            .ThrowsAsync(exception);

    /// <summary>
    /// Verifies that no presence was persisted.
    /// </summary>
    private void VerifyInitializeNeverCalled()
        => _playerPresenceRepositoryMock.Verify(r => r.InitializePeriodPresenceAsync(
            It.IsAny<Guid>(),
            It.IsAny<int>(),
            It.IsAny<DateTime>(),
            It.IsAny<IEnumerable<(Guid Id, Guid LineupId)>>(),
            It.IsAny<double?>(),
            It.IsAny<CancellationToken>()), Times.Never);
}
