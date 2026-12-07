using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.Tournaments.Handlers;
using TTA.BusinessLogic.Features.Tournaments.Queries;
using TTA.Common.Exceptions;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Tests.Features.Tournaments.Handlers;

/// <summary>
/// Unit tests for <see cref="GetTournamentTeamsHandler"/>.
/// </summary>
public class GetTournamentTeamsHandlerTests
{
    private readonly Mock<ITournamentRepository> _tournamentRepositoryMock = new();
    private readonly Mock<ITeamRepository> _teamRepositoryMock = new();
    private readonly GetTournamentTeamsHandler _handler;

    public GetTournamentTeamsHandlerTests()
    {
        _handler = new GetTournamentTeamsHandler(
            _tournamentRepositoryMock.Object,
            _teamRepositoryMock.Object,
            Mock.Of<ILogger<GetTournamentTeamsHandler>>());
    }

    /// <summary>
    /// Verifies that a <see cref="NotFoundException"/> is thrown and no teams are loaded when the tournament does not exist.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowNotFoundException_WhenTournamentDoesNotExist()
    {
        // Arrange
        var tournamentId = Guid.NewGuid();
        _tournamentRepositoryMock
            .Setup(r => r.GetByIdAsync(tournamentId, It.IsAny<CancellationToken>()))
            .ReturnsAsync((Tournament?)null);

        // Act
        var act = () => _handler.Handle(new GetTournamentTeamsQuery(tournamentId), CancellationToken.None);

        // Assert
        (await act.Should().ThrowAsync<NotFoundException>()).Which.Message.Should().Contain(tournamentId.ToString());
        _teamRepositoryMock.Verify(
            r => r.GetByTournamentIdAsync(It.IsAny<Guid>(), It.IsAny<CancellationToken>()), Times.Never);
    }

    /// <summary>
    /// Verifies that registered teams are mapped to responses and the cancellation token is propagated.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnMappedTeams_WhenTournamentHasRosters()
    {
        // Arrange
        var tournamentId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();
        var team = new Team
        {
            Id = Guid.NewGuid(),
            ClubId = Guid.NewGuid(),
            SportId = Guid.NewGuid(),
            Name = "Team A",
            MinBirthYear = 2008,
            Gender = Gender.Female,
            CreatedAt = DateTime.UtcNow
        };
        _tournamentRepositoryMock
            .Setup(r => r.GetByIdAsync(tournamentId, cts.Token))
            .ReturnsAsync(new Tournament { Id = tournamentId });
        _teamRepositoryMock
            .Setup(r => r.GetByTournamentIdAsync(tournamentId, cts.Token))
            .ReturnsAsync([team]);

        // Act
        var result = (await _handler.Handle(new GetTournamentTeamsQuery(tournamentId), cts.Token)).ToList();

        // Assert
        var response = result.Should().ContainSingle().Subject;
        response.Id.Should().Be(team.Id);
        response.ClubId.Should().Be(team.ClubId);
        response.SportId.Should().Be(team.SportId);
        response.Name.Should().Be("Team A");
        response.MinBirthYear.Should().Be(2008);
        response.Gender.Should().Be((int)Gender.Female);
        response.CreatedAt.Should().Be(team.CreatedAt);
        _tournamentRepositoryMock.Verify(r => r.GetByIdAsync(tournamentId, cts.Token), Times.Once);
        _teamRepositoryMock.Verify(r => r.GetByTournamentIdAsync(tournamentId, cts.Token), Times.Once);
    }

    /// <summary>
    /// Verifies that an empty collection is returned when the tournament exists but has no rosters.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnEmptyCollection_WhenTournamentHasNoRosters()
    {
        // Arrange
        var tournamentId = Guid.NewGuid();
        _tournamentRepositoryMock
            .Setup(r => r.GetByIdAsync(tournamentId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(new Tournament { Id = tournamentId });
        _teamRepositoryMock
            .Setup(r => r.GetByTournamentIdAsync(tournamentId, It.IsAny<CancellationToken>()))
            .ReturnsAsync([]);

        // Act
        var result = await _handler.Handle(new GetTournamentTeamsQuery(tournamentId), CancellationToken.None);

        // Assert
        result.Should().BeEmpty();
    }
}
