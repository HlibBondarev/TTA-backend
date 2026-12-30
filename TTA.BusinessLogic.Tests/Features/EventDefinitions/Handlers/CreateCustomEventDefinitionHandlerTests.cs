using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using Npgsql;
using TTA.BusinessLogic.Features.EventDefinitions.Commands;
using TTA.BusinessLogic.Features.EventDefinitions.DTOs;
using TTA.BusinessLogic.Features.EventDefinitions.Handlers;
using TTA.Common.Exceptions;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Tests.Features.EventDefinitions.Handlers;

/// <summary>
/// Unit tests for <see cref="CreateCustomEventDefinitionHandler" />.
/// </summary>
public class CreateCustomEventDefinitionHandlerTests
{
    private readonly Mock<IEventDefinitionRepository> _repositoryMock;
    private readonly Mock<ILogger<CreateCustomEventDefinitionHandler>> _loggerMock;
    private readonly CreateCustomEventDefinitionHandler _handler;

    public CreateCustomEventDefinitionHandlerTests()
    {
        _repositoryMock = new Mock<IEventDefinitionRepository>();
        _loggerMock = new Mock<ILogger<CreateCustomEventDefinitionHandler>>();
        _handler = new CreateCustomEventDefinitionHandler(_repositoryMock.Object, _loggerMock.Object);
    }

    /// <summary>
    /// Verifies that <see cref="CreateCustomEventDefinitionHandler.Handle" /> successfully creates and
    /// persists a custom event definition entity via repository and returns a mapped response DTO with IsEnabled set to false.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldCreateAndReturnEventDefinitionResponse_WhenRepositoryReturnsEntity()
    {
        // Arrange
        var command = new CreateCustomEventDefinitionCommand(
            Id: Guid.NewGuid(),
            SportId: Guid.NewGuid(),
            OwnerId: "auth0|user123",
            Name: "Custom Block",
            ShortName: "C-BLK",
            IsPositive: true,
            IsShot: false,
            Score: 2);

        var createdEntity = new EventDefinition
        {
            Id = command.Id,
            SportId = command.SportId,
            OwnerId = command.OwnerId,
            Name = command.Name,
            ShortName = command.ShortName,
            IsPositive = command.IsPositive,
            IsShot = command.IsShot,
            Score = command.Score,
            IsSoftDeleted = false,
            CreatedAt = DateTime.UtcNow
        };

        _repositoryMock
            .Setup(r => r.UpsertCustomAsync(It.Is<EventDefinition>(e =>
                e.Id == command.Id &&
                e.SportId == command.SportId &&
                e.OwnerId == command.OwnerId &&
                e.Name == command.Name &&
                e.ShortName == command.ShortName &&
                e.IsPositive == command.IsPositive &&
                e.IsShot == command.IsShot &&
                e.Score == command.Score &&
                !e.IsSoftDeleted), It.IsAny<CancellationToken>()))
            .ReturnsAsync(createdEntity);

        // Act
        var result = await _handler.Handle(command, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        result.Id.Should().Be(command.Id);
        result.SportId.Should().Be(command.SportId);
        result.Name.Should().Be("Custom Block");
        result.ShortName.Should().Be("C-BLK");
        result.IsPositive.Should().BeTrue();
        result.IsShot.Should().BeFalse();
        result.Score.Should().Be(2);
        result.IsCustom.Should().BeTrue();
        result.IsEnabled.Should().BeFalse();
        result.SortOrder.Should().Be(0);

        _repositoryMock.Verify(r => r.UpsertCustomAsync(It.IsAny<EventDefinition>(), It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that <see cref="CreateCustomEventDefinitionHandler.Handle"/> correctly passes and maps the <c>IsShot</c> flag 
    /// when creating a custom event definition that represents a shot.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldCorrectlyMapIsShotFlag_WhenIsShotIsTrue()
    {
        // Arrange
        var command = new CreateCustomEventDefinitionCommand(
            Id: Guid.NewGuid(),
            SportId: Guid.NewGuid(),
            OwnerId: "auth0|user123",
            Name: "Custom Penalty Shot",
            ShortName: "C-PEN",
            IsPositive: true,
            IsShot: true);

        var createdEntity = new EventDefinition
        {
            Id = command.Id,
            SportId = command.SportId,
            OwnerId = command.OwnerId,
            Name = command.Name,
            ShortName = command.ShortName,
            IsPositive = command.IsPositive,
            IsShot = command.IsShot,
            IsSoftDeleted = false,
            CreatedAt = DateTime.UtcNow
        };

        _repositoryMock
            .Setup(r => r.UpsertCustomAsync(It.Is<EventDefinition>(e =>
                e.Id == command.Id &&
                e.IsShot == true), It.IsAny<CancellationToken>()))
            .ReturnsAsync(createdEntity);

        // Act
        var result = await _handler.Handle(command, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        result.IsShot.Should().BeTrue("IsShot must be mapped to true in response DTO");

        _repositoryMock.Verify(r => r.UpsertCustomAsync(It.IsAny<EventDefinition>(), It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that <see cref="CreateCustomEventDefinitionHandler.Handle" /> throws an 
    /// <see cref="InvalidOperationException" /> when repository persistence fails and returns null.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowInvalidOperationException_WhenRepositoryReturnsNull()
    {
        // Arrange
        var command = new CreateCustomEventDefinitionCommand(
            Id: Guid.NewGuid(),
            SportId: Guid.NewGuid(),
            OwnerId: "auth0|user123",
            Name: "Failed Event",
            ShortName: "FAIL",
            IsPositive: false,
            IsShot: false);

        _repositoryMock
            .Setup(r => r.UpsertCustomAsync(It.IsAny<EventDefinition>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync((EventDefinition?)null);

        // Act
        Func<Task> act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<InvalidOperationException>()
            .WithMessage($"Failed to create custom event definition {command.Id}.");

        _repositoryMock.Verify(r => r.UpsertCustomAsync(It.IsAny<EventDefinition>(), It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that <see cref="CreateCustomEventDefinitionHandler.Handle" /> correctly passes 
    /// the cancellation token to the repository method call.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldPassCancellationTokenToRepository()
    {
        // Arrange
        var command = new CreateCustomEventDefinitionCommand(
            Id: Guid.NewGuid(),
            SportId: Guid.NewGuid(),
            OwnerId: "auth0|user123",
            Name: "Test Event",
            ShortName: "TEST",
            IsPositive: true,
            IsShot: false);

        using var cts = new CancellationTokenSource();
        var cancellationToken = cts.Token;

        var createdEntity = new EventDefinition
        {
            Id = command.Id,
            SportId = command.SportId,
            OwnerId = command.OwnerId,
            Name = command.Name,
            ShortName = command.ShortName,
            IsPositive = command.IsPositive,
            IsShot = command.IsShot,
            CreatedAt = DateTime.UtcNow
        };

        _repositoryMock
            .Setup(r => r.UpsertCustomAsync(It.IsAny<EventDefinition>(), cancellationToken))
            .ReturnsAsync(createdEntity);

        // Act
        await _handler.Handle(command, cancellationToken);

        // Assert
        _repositoryMock.Verify(r => r.UpsertCustomAsync(It.IsAny<EventDefinition>(), cancellationToken), Times.Once);
    }

    /// <summary>
    /// Verifies that <see cref="CreateCustomEventDefinitionHandler.Handle" /> catches a <see cref="PostgresException" />
    /// with SQLSTATE P0001 and throws a <see cref="ConflictException" />.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowConflictException_WhenDatabaseRuleFails()
    {
        // Arrange
        var command = new CreateCustomEventDefinitionCommand(
            Id: Guid.NewGuid(),
            SportId: Guid.NewGuid(),
            OwnerId: "user-123",
            Name: "Custom Action",
            ShortName: "CA",
            IsPositive: true,
            IsShot: false
        );

        var postgresException = new PostgresException("Cannot update or reuse a soft-deleted event definition.", "ERROR", "ERROR", "P0001");

        _repositoryMock
            .Setup(r => r.UpsertCustomAsync(It.IsAny<EventDefinition>(), It.IsAny<CancellationToken>()))
            .ThrowsAsync(postgresException);

        // Act
        Func<Task> act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ConflictException>()
            .WithMessage("Cannot update or reuse a soft-deleted event definition.");
    }

    /// <summary>
    /// Verifies that <see cref="CreateCustomEventDefinitionHandler.Handle"/> succeeds when creating a custom 
    /// event definition with the same name as an existing definition for the same owner, but with an opposite IsPositive flag.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldCreateAndReturnEventDefinitionResponse_WhenOppositeIsPositiveCustomDefinitionExists()
    {
        // Arrange
        var command = new CreateCustomEventDefinitionCommand(
            Id: Guid.NewGuid(),
            SportId: Guid.NewGuid(),
            OwnerId: "auth0|user123",
            Name: "Foul",
            ShortName: "FOL-P",
            IsPositive: true,
            IsShot: false);

        var createdEntity = new EventDefinition
        {
            Id = command.Id,
            SportId = command.SportId,
            OwnerId = command.OwnerId,
            Name = command.Name,
            ShortName = command.ShortName,
            IsPositive = command.IsPositive,
            IsShot = command.IsShot,
            IsSoftDeleted = false,
            CreatedAt = DateTime.UtcNow
        };

        _repositoryMock
            .Setup(r => r.UpsertCustomAsync(It.Is<EventDefinition>(e =>
                e.Id == command.Id &&
                e.Name == "Foul" &&
                e.IsPositive == true), It.IsAny<CancellationToken>()))
            .ReturnsAsync(createdEntity);

        // Act
        var result = await _handler.Handle(command, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        result.Id.Should().Be(command.Id);
        result.Name.Should().Be("Foul");
        result.IsPositive.Should().BeTrue();
        result.IsShot.Should().BeFalse();
        result.IsEnabled.Should().BeFalse();
        result.SortOrder.Should().Be(0);

        _repositoryMock.Verify(r => r.UpsertCustomAsync(It.IsAny<EventDefinition>(), It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that <see cref="CreateCustomEventDefinitionHandler.Handle"/> throws <see cref="ConflictException"/>
    /// when the underlying repository throws a PostgreSQL P0001 exception due to a duplicate active name and positivity.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowConflictException_WhenRepositoryThrowsP0001PostgresException()
    {
        // Arrange
        var command = new CreateCustomEventDefinitionCommand(
            Id: Guid.NewGuid(),
            SportId: Guid.NewGuid(),
            OwnerId: "auth0|test-user",
            Name: "Duplicate Action",
            ShortName: "DUP",
            IsPositive: true,
            IsShot: false
        );

        var postgresException = new PostgresException(
            "An active custom event definition with this name and positivity already exists for the sport.",
            "ERROR",
            "ERROR",
            "P0001"
        );

        _repositoryMock
            .Setup(r => r.UpsertCustomAsync(It.IsAny<EventDefinition>(), It.IsAny<CancellationToken>()))
            .ThrowsAsync(postgresException);

        // Act
        Func<Task> act = async () => await _handler.Handle(command, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<ConflictException>()
            .WithMessage("*An active custom event definition with this name and positivity already exists for the sport.*");
    }

    /// <summary>
    /// Verifies that <see cref="CreateCustomEventDefinitionHandler.Handle"/> passes <c>FoulImpact</c> and
    /// <c>PenaltyDurationSeconds</c> from the command to the repository entity and maps the repository-returned
    /// entity values into the response DTO independently.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldMapFoulImpactAndPenaltyDuration_WhenProvided()
    {
        // Arrange
        var command = new CreateCustomEventDefinitionCommand(
            Id: Guid.NewGuid(),
            SportId: Guid.NewGuid(),
            OwnerId: "auth0|user123",
            Name: "Custom Red Card",
            ShortName: "CRC",
            IsPositive: false,
            FoulImpact: FoulImpact.DisqualificationWithSub,
            PenaltyDurationSeconds: 18);

        var persistedEntity = new EventDefinition
        {
            Id = command.Id,
            SportId = command.SportId,
            OwnerId = command.OwnerId,
            Name = command.Name,
            ShortName = command.ShortName,
            IsPositive = command.IsPositive,
            IsShot = command.IsShot,
            Score = command.Score,
            FoulImpact = FoulImpact.DisqualificationNoSub,
            PenaltyDurationSeconds = 300,
            IsSoftDeleted = false,
            CreatedAt = DateTime.UtcNow
        };

        EventDefinition? captured = null;
        _repositoryMock
            .Setup(r => r.UpsertCustomAsync(It.IsAny<EventDefinition>(), It.IsAny<CancellationToken>()))
            .Callback<EventDefinition, CancellationToken>((e, _) => captured = e)
            .ReturnsAsync(persistedEntity);

        // Act
        var result = await _handler.Handle(command, CancellationToken.None);

        // Assert
        captured.Should().NotBeNull();
        captured!.FoulImpact.Should().Be(FoulImpact.DisqualificationWithSub);
        captured.PenaltyDurationSeconds.Should().Be(18);

        result.FoulImpact.Should().Be(FoulImpact.DisqualificationNoSub);
        result.PenaltyDurationSeconds.Should().Be(300);
    }

    /// <summary>
    /// Verifies that the command defaults to <see cref="FoulImpact.None"/> with no penalty duration, and that
    /// the request-to-command mapping preserves both fields.
    /// </summary>
    [Fact]
    public void ToCommand_ShouldPreserveFoulImpactAndPenaltyDuration()
    {
        // Arrange
        var request = new CreateCustomEventDefinitionRequest(
            Guid.NewGuid(), "Custom", "C", false,
            FoulImpact: FoulImpact.DisqualificationNoSub, PenaltyDurationSeconds: 300);

        // Act
        var command = request.ToCommand(Guid.NewGuid(), "auth0|user123");

        // Assert
        command.FoulImpact.Should().Be(FoulImpact.DisqualificationNoSub);
        command.PenaltyDurationSeconds.Should().Be(300);
        new CreateCustomEventDefinitionCommand(Guid.NewGuid(), Guid.NewGuid(), "u", "n", "s", true)
            .FoulImpact.Should().Be(FoulImpact.None);
    }

    /// <summary>
    /// Verifies that <see cref="CreateCustomEventDefinitionHandler.Handle"/> passes <c>IsTeamEvent</c> from the command
    /// to the repository entity and maps the repository-returned value into the response DTO independently.
    /// </summary>
    /// <param name="requested">The team event flag sent by the client.</param>
    /// <param name="persisted">The team event flag returned by the repository.</param>
    [Theory]
    [InlineData(true, true)]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    public async Task Handle_ShouldMapIsTeamEvent_ToEntityAndResponse(bool requested, bool persisted)
    {
        // Arrange
        var command = new CreateCustomEventDefinitionCommand(
            Id: Guid.NewGuid(),
            SportId: Guid.NewGuid(),
            OwnerId: "auth0|user123",
            Name: "Coach Challenge",
            ShortName: "CCH",
            IsPositive: true,
            IsTeamEvent: requested);

        EventDefinition? captured = null;
        _repositoryMock
            .Setup(r => r.UpsertCustomAsync(It.IsAny<EventDefinition>(), It.IsAny<CancellationToken>()))
            .Callback<EventDefinition, CancellationToken>((e, _) => captured = e)
            .ReturnsAsync(new EventDefinition
            {
                Id = command.Id,
                SportId = command.SportId,
                OwnerId = command.OwnerId,
                Name = command.Name,
                ShortName = command.ShortName,
                IsPositive = command.IsPositive,
                IsTeamEvent = persisted
            });

        // Act
        var result = await _handler.Handle(command, CancellationToken.None);

        // Assert
        captured.Should().NotBeNull();
        captured!.IsTeamEvent.Should().Be(requested);
        result.IsTeamEvent.Should().Be(persisted);
    }

    /// <summary>
    /// Verifies that the request-to-command mapping preserves <c>IsTeamEvent</c>, and that both the request and
    /// the command default to <c>false</c> so that existing clients keep working unchanged.
    /// </summary>
    [Fact]
    public void ToCommand_ShouldPreserveIsTeamEvent_AndDefaultToFalse()
    {
        // Arrange
        var defaultRequest = new CreateCustomEventDefinitionRequest(Guid.NewGuid(), "Custom", "C", true);
        var teamRequest = defaultRequest with { IsTeamEvent = true };

        // Act
        var defaultCommand = defaultRequest.ToCommand(Guid.NewGuid(), "auth0|user123");
        var teamCommand = teamRequest.ToCommand(Guid.NewGuid(), "auth0|user123");

        // Assert
        defaultRequest.IsTeamEvent.Should().BeFalse();
        defaultCommand.IsTeamEvent.Should().BeFalse();
        teamCommand.IsTeamEvent.Should().BeTrue();
        new CreateCustomEventDefinitionCommand(Guid.NewGuid(), Guid.NewGuid(), "u", "n", "s", true)
            .IsTeamEvent.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that <see cref="CreateCustomEventDefinitionHandler.Handle"/> passes <c>PossessionChange</c> and
    /// <c>IsOwnGoal</c> from the command to the repository entity and maps the repository-returned values into the
    /// response DTO independently.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldMapPossessionChangeAndIsOwnGoal_ToEntityAndResponse()
    {
        // Arrange
        var command = new CreateCustomEventDefinitionCommand(
            Id: Guid.NewGuid(),
            SportId: Guid.NewGuid(),
            OwnerId: "auth0|user123",
            Name: "Deflected Own Goal",
            ShortName: "DOG",
            IsPositive: false,
            Score: 1,
            PossessionChange: PossessionChange.Lost,
            IsOwnGoal: true);

        EventDefinition? captured = null;
        _repositoryMock
            .Setup(r => r.UpsertCustomAsync(It.IsAny<EventDefinition>(), It.IsAny<CancellationToken>()))
            .Callback<EventDefinition, CancellationToken>((e, _) => captured = e)
            .ReturnsAsync(new EventDefinition
            {
                Id = command.Id,
                SportId = command.SportId,
                OwnerId = command.OwnerId,
                Name = command.Name,
                ShortName = command.ShortName,
                PossessionChange = PossessionChange.Gained,
                IsOwnGoal = false
            });

        // Act
        var result = await _handler.Handle(command, CancellationToken.None);

        // Assert
        captured.Should().NotBeNull();
        captured!.PossessionChange.Should().Be(PossessionChange.Lost);
        captured.IsOwnGoal.Should().BeTrue();
        result.PossessionChange.Should().Be(PossessionChange.Gained);
        result.IsOwnGoal.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that the request-to-command mapping preserves <c>PossessionChange</c> and <c>IsOwnGoal</c>, and that both
    /// default to neutral values so that existing clients keep working unchanged.
    /// </summary>
    [Fact]
    public void ToCommand_ShouldPreservePossessionChangeAndIsOwnGoal_AndDefaultToNeutralValues()
    {
        // Arrange
        var defaultRequest = new CreateCustomEventDefinitionRequest(Guid.NewGuid(), "Custom", "C", false, Score: 1);
        var ownGoalRequest = defaultRequest with { PossessionChange = PossessionChange.Lost, IsOwnGoal = true };

        // Act
        var defaultCommand = defaultRequest.ToCommand(Guid.NewGuid(), "auth0|user123");
        var ownGoalCommand = ownGoalRequest.ToCommand(Guid.NewGuid(), "auth0|user123");

        // Assert
        (defaultCommand.PossessionChange, defaultCommand.IsOwnGoal).Should().Be((PossessionChange.None, false));
        (ownGoalCommand.PossessionChange, ownGoalCommand.IsOwnGoal).Should().Be((PossessionChange.Lost, true));
        var command = new CreateCustomEventDefinitionCommand(Guid.NewGuid(), Guid.NewGuid(), "u", "n", "s", true);
        (command.PossessionChange, command.IsOwnGoal).Should().Be((PossessionChange.None, false));
    }
}
