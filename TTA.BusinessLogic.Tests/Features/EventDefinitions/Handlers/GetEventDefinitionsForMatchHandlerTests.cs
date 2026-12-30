using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.EventDefinitions.Handlers;
using TTA.BusinessLogic.Features.EventDefinitions.Queries;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Repository.Api;
using TTA.DataAccess.Repository.Projections;
using Match = TTA.DataAccess.Models.Match;


namespace TTA.BusinessLogic.Tests.Features.EventDefinitions.Handlers;

/// <summary>
/// Unit tests for <see cref="GetEventDefinitionsForMatchHandler"/>.
/// </summary>
public class GetEventDefinitionsForMatchHandlerTests
{
    private readonly Mock<IEventDefinitionRepository> _eventDefinitionRepositoryMock;
    private readonly Mock<IMatchRepository> _matchRepositoryMock;
    private readonly Mock<ILogger<GetEventDefinitionsForMatchHandler>> _loggerMock;
    private readonly GetEventDefinitionsForMatchHandler _handler;

    public GetEventDefinitionsForMatchHandlerTests()
    {
        _eventDefinitionRepositoryMock = new Mock<IEventDefinitionRepository>();
        _matchRepositoryMock = new Mock<IMatchRepository>();
        _loggerMock = new Mock<ILogger<GetEventDefinitionsForMatchHandler>>();
        _handler = new GetEventDefinitionsForMatchHandler(
            _eventDefinitionRepositoryMock.Object,
            _matchRepositoryMock.Object,
            _loggerMock.Object);
    }

    /// <summary>
    /// Verifies that <see cref="GetEventDefinitionsForMatchHandler.Handle"/> returns fully mapped event definition responses
    /// enriched with custom, positivity, shot classification, and preset metadata when a user identifier is provided.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnMappedDefinitions_WhenUserIsProvided()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var sportId = Guid.NewGuid();
        var userId = "auth0|69cf7ec5eff8f1358a0b9ae0";

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(new Match { Id = matchId });

        var def1Id = Guid.NewGuid();
        var def2Id = Guid.NewGuid();

        var mockProjections = new List<UserEventDefinitionProjection>
        {
            new(
                Id: def1Id,
                SportId: sportId,
                Name: "Goal",
                ShortName: "G",
                IsPositive: true,
                IsShot: true,
                Score: 1,
                FoulImpact: FoulImpact.None,
                PenaltyDurationSeconds: null,
                IsTeamEvent: false,
                PossessionChange: PossessionChange.None,
                IsOwnGoal: false,
                IsCustom: false,
                IsEnabled: true,
                SortOrder: 1
            ),
            new(
                Id: def2Id,
                SportId: sportId,
                Name: "Custom TTA",
                ShortName: "CTTA",
                IsPositive: false,
                IsShot: false,
                Score: 0,
                FoulImpact: FoulImpact.None,
                PenaltyDurationSeconds: null,
                IsTeamEvent: false,
                PossessionChange: PossessionChange.None,
                IsOwnGoal: false,
                IsCustom: true,
                IsEnabled: false,
                SortOrder: 2
            )
        };

        _eventDefinitionRepositoryMock
            .Setup(r => r.GetMatchEventDefinitionsAsync(matchId, userId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(mockProjections);

        var query = new GetEventDefinitionsForMatchQuery(matchId, userId);

        // Act
        var result = await _handler.Handle(query, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        var list = result.ToList();
        list.Should().HaveCount(2);

        // Verify full field mapping for Item 0 (Goal - shot action)
        list[0].Id.Should().Be(def1Id);
        list[0].SportId.Should().Be(sportId);
        list[0].Name.Should().Be("Goal");
        list[0].ShortName.Should().Be("G");
        list[0].IsPositive.Should().BeTrue();
        list[0].IsShot.Should().BeTrue("IsShot must be mapped to true for Goal");
        list[0].Score.Should().Be(1);
        list[0].IsCustom.Should().BeFalse();
        list[0].IsEnabled.Should().BeTrue();
        list[0].SortOrder.Should().Be(1);

        // Verify full field mapping for Item 1 (Custom action)
        list[1].Id.Should().Be(def2Id);
        list[1].SportId.Should().Be(sportId);
        list[1].Name.Should().Be("Custom TTA");
        list[1].ShortName.Should().Be("CTTA");
        list[1].IsPositive.Should().BeFalse();
        list[1].IsShot.Should().BeFalse();
        list[1].Score.Should().Be(0);
        list[1].IsCustom.Should().BeTrue();
        list[1].IsEnabled.Should().BeFalse();
        list[1].SortOrder.Should().Be(2);

        _matchRepositoryMock.Verify(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()), Times.Once);
        _eventDefinitionRepositoryMock.Verify(r => r.GetMatchEventDefinitionsAsync(matchId, userId, It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that <see cref="GetEventDefinitionsForMatchHandler.Handle"/> correctly maps the <c>IsShot</c> property
    /// from <see cref="UserEventDefinitionProjection"/> to <see cref="EventDefinitionResponse"/>.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldCorrectlyMapIsShotFlag_ForShotAndNonShotDefinitions()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var sportId = Guid.NewGuid();

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(new Match { Id = matchId });

        var nonShotProjection = new UserEventDefinitionProjection(
            Id: Guid.NewGuid(), SportId: sportId, Name: "Exclusion", ShortName: "E",
            IsPositive: false, IsShot: false, Score: 0, FoulImpact: FoulImpact.None, PenaltyDurationSeconds: null, IsTeamEvent: false, PossessionChange: PossessionChange.Lost, IsOwnGoal: true, IsCustom: false, IsEnabled: true, SortOrder: 1);

        var shotProjection = new UserEventDefinitionProjection(
            Id: Guid.NewGuid(), SportId: sportId, Name: "Shot on Target", ShortName: "SOT",
            IsPositive: true, IsShot: true, Score: 0, FoulImpact: FoulImpact.None, PenaltyDurationSeconds: null, IsTeamEvent: false, PossessionChange: PossessionChange.Gained, IsOwnGoal: false, IsCustom: false, IsEnabled: true, SortOrder: 2);

        _eventDefinitionRepositoryMock
            .Setup(r => r.GetMatchEventDefinitionsAsync(matchId, null, It.IsAny<CancellationToken>()))
            .ReturnsAsync(new[] { nonShotProjection, shotProjection });

        var query = new GetEventDefinitionsForMatchQuery(matchId, null);

        // Act
        var result = (await _handler.Handle(query, CancellationToken.None)).ToList();

        // Assert
        result.Should().HaveCount(2);
        result[0].IsShot.Should().BeFalse("non-shot definition must map IsShot as false");
        result[1].IsShot.Should().BeTrue("shot definition must map IsShot as true");
        result.Select(d => (d.PossessionChange, d.IsOwnGoal))
            .Should().Equal((PossessionChange.Lost, true), (PossessionChange.Gained, false));
    }

    /// <summary>
    /// Verifies that <see cref="GetEventDefinitionsForMatchHandler.Handle"/> retrieves active system default definitions
    /// when the user identifier is null, preserving disciplinary metadata.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnSystemDefaults_WhenUserIdIsNull()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var sportId = Guid.NewGuid();

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(new Match { Id = matchId });

        var mockProjections = new List<UserEventDefinitionProjection>
        {
            new(
                Id: Guid.NewGuid(),
                SportId: sportId,
                Name: "Goal",
                ShortName: "G",
                IsPositive: true,
                IsShot: true,
                Score: 1,
                FoulImpact: FoulImpact.None,
                PenaltyDurationSeconds: null,
                IsTeamEvent: false,
                PossessionChange: PossessionChange.None,
                IsOwnGoal: false,
                IsCustom: false,
                IsEnabled: true,
                SortOrder: 1
            ),
            new(
                Id: Guid.NewGuid(),
                SportId: sportId,
                Name: "Exclusion",
                ShortName: "E",
                IsPositive: false,
                IsShot: false,
                Score: 0,
                FoulImpact: FoulImpact.PersonalFoul,
                PenaltyDurationSeconds: 18,
                IsTeamEvent: false,
                PossessionChange: PossessionChange.None,
                IsOwnGoal: false,
                IsCustom: false,
                IsEnabled: true,
                SortOrder: 2
            )
        };

        _eventDefinitionRepositoryMock
            .Setup(r => r.GetMatchEventDefinitionsAsync(matchId, null, It.IsAny<CancellationToken>()))
            .ReturnsAsync(mockProjections);

        var query = new GetEventDefinitionsForMatchQuery(matchId, null);

        // Act
        var result = await _handler.Handle(query, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        var list = result.ToList();
        list.Should().HaveCount(2);

        list[0].Name.Should().Be("Goal");
        list[0].IsShot.Should().BeTrue();
        list[0].FoulImpact.Should().Be(FoulImpact.None);
        list[0].PenaltyDurationSeconds.Should().BeNull();

        list[1].Name.Should().Be("Exclusion");
        list[1].FoulImpact.Should().Be(FoulImpact.PersonalFoul);
        list[1].PenaltyDurationSeconds.Should().Be(18);

        _matchRepositoryMock.Verify(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()), Times.Once);
        _eventDefinitionRepositoryMock.Verify(r => r.GetMatchEventDefinitionsAsync(matchId, null, It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that <see cref="GetEventDefinitionsForMatchHandler.Handle"/> returns an empty collection
    /// when no definitions are returned from the repository layer.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnEmptyCollection_WhenNoDefinitionsFound()
    {
        // Arrange
        var matchId = Guid.NewGuid();

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(new Match { Id = matchId });

        _eventDefinitionRepositoryMock
            .Setup(r => r.GetMatchEventDefinitionsAsync(matchId, It.IsAny<string?>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(Enumerable.Empty<UserEventDefinitionProjection>());

        var query = new GetEventDefinitionsForMatchQuery(matchId);

        // Act
        var result = await _handler.Handle(query, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        result.Should().BeEmpty();

        _matchRepositoryMock.Verify(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()), Times.Once);
        _eventDefinitionRepositoryMock.Verify(r => r.GetMatchEventDefinitionsAsync(matchId, null, It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that <see cref="GetEventDefinitionsForMatchHandler.Handle"/> throws <see cref="KeyNotFoundException"/>
    /// when the specified match identifier does not exist in the database.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowKeyNotFoundException_WhenMatchDoesNotExist()
    {
        // Arrange
        var nonExistentMatchId = Guid.NewGuid();

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(nonExistentMatchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync((Match?)null);

        var query = new GetEventDefinitionsForMatchQuery(nonExistentMatchId);

        // Act
        Func<Task> act = async () => await _handler.Handle(query, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<KeyNotFoundException>()
            .WithMessage($"Match with ID '{nonExistentMatchId}' was not found.");

        _matchRepositoryMock.Verify(r => r.GetByIdAsync(nonExistentMatchId, It.IsAny<CancellationToken>()), Times.Once);
        _eventDefinitionRepositoryMock.Verify(r => r.GetMatchEventDefinitionsAsync(It.IsAny<Guid>(), It.IsAny<string?>(), It.IsAny<CancellationToken>()), Times.Never);
    }

    /// <summary>
    /// Verifies that <see cref="GetEventDefinitionsForMatchHandler.Handle"/> passes the provided
    /// <see cref="CancellationToken"/> directly to repository method calls.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldPassCancellationTokenToRepository()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();
        var cancellationToken = cts.Token;

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, cancellationToken))
            .ReturnsAsync(new Match { Id = matchId });

        _eventDefinitionRepositoryMock
            .Setup(r => r.GetMatchEventDefinitionsAsync(matchId, null, cancellationToken))
            .ReturnsAsync(Enumerable.Empty<UserEventDefinitionProjection>());

        var query = new GetEventDefinitionsForMatchQuery(matchId);

        // Act
        await _handler.Handle(query, cancellationToken);

        // Assert
        _matchRepositoryMock.Verify(r => r.GetByIdAsync(matchId, cancellationToken), Times.Once);
        _eventDefinitionRepositoryMock.Verify(r => r.GetMatchEventDefinitionsAsync(matchId, null, cancellationToken), Times.Once);
    }

    /// <summary>
    /// Verifies that <see cref="GetEventDefinitionsForMatchHandler.Handle"/> maps <c>IsTeamEvent</c>
    /// from repository projections into response DTOs for both team-level and player-level events.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldMapIsTeamEvent_ForTeamAndPlayerDefinitions()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var sportId = Guid.NewGuid();
        var projections = new List<UserEventDefinitionProjection>
        {
            new(Guid.NewGuid(), sportId, "Timeout", "TA", true, false, 0, FoulImpact.None, null, true, PossessionChange.None, false, false, true, 1),
            new(Guid.NewGuid(), sportId, "Steal", "ST", true, false, 0, FoulImpact.None, null, false, PossessionChange.None, false, false, true, 2)
        };

        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(new Match { Id = matchId });
        _eventDefinitionRepositoryMock
            .Setup(r => r.GetMatchEventDefinitionsAsync(matchId, null, It.IsAny<CancellationToken>()))
            .ReturnsAsync(projections);

        // Act
        var result = (await _handler.Handle(new GetEventDefinitionsForMatchQuery(matchId, null), CancellationToken.None)).ToList();

        // Assert
        result.Select(r => r.IsTeamEvent).Should().Equal(true, false);
        result.Should().OnlyContain(r => !r.IsCustom && r.IsEnabled);
    }
}