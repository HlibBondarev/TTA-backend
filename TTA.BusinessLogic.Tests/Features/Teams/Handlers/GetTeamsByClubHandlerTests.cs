using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.Teams.Handlers;
using TTA.BusinessLogic.Features.Teams.Queries;
using TTA.Common.Exceptions;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Tests.Features.Teams.Handlers;

/// <summary>
/// Unit tests for <see cref="GetTeamsByClubHandler"/>.
/// </summary>
public class GetTeamsByClubHandlerTests
{
    private readonly Mock<IClubRepository> _clubRepositoryMock = new();
    private readonly Mock<ITeamRepository> _teamRepositoryMock = new();
    private readonly GetTeamsByClubHandler _handler;

    public GetTeamsByClubHandlerTests()
    {
        _handler = new GetTeamsByClubHandler(
            _clubRepositoryMock.Object,
            _teamRepositoryMock.Object,
            Mock.Of<ILogger<GetTeamsByClubHandler>>());
    }

    /// <summary>
    /// Verifies that a <see cref="NotFoundException"/> is thrown and no teams are loaded when the club does not exist.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowNotFoundException_WhenClubDoesNotExist()
    {
        // Arrange
        var clubId = Guid.NewGuid();
        _clubRepositoryMock
            .Setup(r => r.GetByIdAsync(clubId, It.IsAny<CancellationToken>()))
            .ReturnsAsync((Club?)null);

        // Act
        var act = () => _handler.Handle(new GetTeamsByClubQuery(clubId), CancellationToken.None);

        // Assert
        (await act.Should().ThrowAsync<NotFoundException>()).Which.Message.Should().Contain(clubId.ToString());
        _teamRepositoryMock.Verify(
            r => r.GetByClubIdAsync(It.IsAny<Guid>(), It.IsAny<CancellationToken>()), Times.Never);
    }

    /// <summary>
    /// Verifies that club teams are mapped to responses and the cancellation token is propagated.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnMappedTeams_WhenClubHasTeams()
    {
        // Arrange
        var clubId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();
        var team = new Team
        {
            Id = Guid.NewGuid(),
            ClubId = clubId,
            SportId = Guid.NewGuid(),
            Name = "Team A",
            MinBirthYear = 2010,
            Gender = Gender.Male,
            CreatedAt = DateTime.UtcNow
        };
        _clubRepositoryMock
            .Setup(r => r.GetByIdAsync(clubId, cts.Token))
            .ReturnsAsync(new Club { Id = clubId });
        _teamRepositoryMock
            .Setup(r => r.GetByClubIdAsync(clubId, cts.Token))
            .ReturnsAsync([team]);

        // Act
        var result = await _handler.Handle(new GetTeamsByClubQuery(clubId), cts.Token);

        // Assert
        var response = result.Should().ContainSingle().Subject;
        response.Id.Should().Be(team.Id);
        response.ClubId.Should().Be(clubId);
        response.MinBirthYear.Should().Be(2010);
        response.Gender.Should().Be((int)Gender.Male);
        _clubRepositoryMock.Verify(r => r.GetByIdAsync(clubId, cts.Token), Times.Once);
        _teamRepositoryMock.Verify(r => r.GetByClubIdAsync(clubId, cts.Token), Times.Once);
    }

    /// <summary>
    /// Verifies that an empty collection is returned when the club exists but has no teams.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnEmptyCollection_WhenClubHasNoTeams()
    {
        // Arrange
        var clubId = Guid.NewGuid();
        _clubRepositoryMock
            .Setup(r => r.GetByIdAsync(clubId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(new Club { Id = clubId });
        _teamRepositoryMock
            .Setup(r => r.GetByClubIdAsync(clubId, It.IsAny<CancellationToken>()))
            .ReturnsAsync([]);

        // Act
        var result = await _handler.Handle(new GetTeamsByClubQuery(clubId), CancellationToken.None);

        // Assert
        result.Should().BeEmpty();
    }
}
