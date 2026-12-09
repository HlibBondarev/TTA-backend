using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.Teams.Handlers;
using TTA.BusinessLogic.Features.Teams.Queries;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Tests.Features.Teams.Handlers;

/// <summary>
/// Unit tests for <see cref="GetTeamsHandler"/>.
/// </summary>
public class GetTeamsHandlerTests
{
    private readonly Mock<ITeamRepository> _repositoryMock = new();
    private readonly GetTeamsHandler _handler;

    public GetTeamsHandlerTests()
    {
        _handler = new GetTeamsHandler(_repositoryMock.Object, Mock.Of<ILogger<GetTeamsHandler>>());
    }

    /// <summary>
    /// Verifies that teams are mapped to responses and the sport filter and token are forwarded.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnMappedTeams_WhenTeamsExist()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();
        var team = new Team
        {
            Id = Guid.NewGuid(),
            ClubId = Guid.NewGuid(),
            SportId = sportId,
            Name = "Team A",
            Gender = Gender.Male,
            CreatedAt = DateTime.UtcNow
        };
        _repositoryMock.Setup(r => r.GetAllAsync(sportId, cts.Token)).ReturnsAsync([team]);

        // Act
        var result = await _handler.Handle(new GetTeamsQuery(sportId), cts.Token);

        // Assert
        var response = result.Should().ContainSingle().Subject;
        response.Id.Should().Be(team.Id);
        response.SportId.Should().Be(sportId);
        response.MinBirthYear.Should().BeNull();
        response.Gender.Should().Be((int)Gender.Male);
        _repositoryMock.Verify(r => r.GetAllAsync(sportId, cts.Token), Times.Once);
    }

    /// <summary>
    /// Verifies that no sport filter is applied and an empty collection is returned when no teams exist.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnEmptyCollection_WhenNoTeamsMatch()
    {
        // Arrange
        _repositoryMock.Setup(r => r.GetAllAsync(null, It.IsAny<CancellationToken>())).ReturnsAsync([]);

        // Act
        var result = await _handler.Handle(new GetTeamsQuery(), CancellationToken.None);

        // Assert
        result.Should().BeEmpty();
        _repositoryMock.Verify(r => r.GetAllAsync(null, It.IsAny<CancellationToken>()), Times.Once);
    }
}
