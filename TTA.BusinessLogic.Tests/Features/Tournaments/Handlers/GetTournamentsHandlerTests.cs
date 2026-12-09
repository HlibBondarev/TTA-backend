using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.Tournaments.Handlers;
using TTA.BusinessLogic.Features.Tournaments.Queries;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Tests.Features.Tournaments.Handlers;

/// <summary>
/// Unit tests for <see cref="GetTournamentsHandler"/>.
/// </summary>
public class GetTournamentsHandlerTests
{
    private readonly Mock<ITournamentRepository> _repositoryMock = new();
    private readonly GetTournamentsHandler _handler;

    public GetTournamentsHandlerTests()
    {
        _handler = new GetTournamentsHandler(_repositoryMock.Object, Mock.Of<ILogger<GetTournamentsHandler>>());
    }

    /// <summary>
    /// Verifies that tournaments are mapped to responses in repository order and the filters and token are forwarded.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnMappedTournaments_WhenTournamentsExist()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();
        var first = BuildTournament("Alpha Cup", sportId);
        var second = BuildTournament("Beta Cup", sportId);
        _repositoryMock
            .Setup(r => r.GetAllAsync(sportId, true, cts.Token))
            .ReturnsAsync([first, second]);

        // Act
        var result = (await _handler.Handle(new GetTournamentsQuery(sportId, true), cts.Token)).ToList();

        // Assert
        result.Should().HaveCount(2);
        result[0].Should().BeEquivalentTo(first, o => o.ExcludingMissingMembers());
        result[1].Id.Should().Be(second.Id);
        result[1].Name.Should().Be("Beta Cup");
        _repositoryMock.Verify(r => r.GetAllAsync(sportId, true, cts.Token), Times.Once);
    }

    /// <summary>
    /// Verifies that the default query excludes JIT tournaments and applies no sport filter.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldUseDefaultFilters_WhenQueryHasNoArguments()
    {
        // Arrange
        _repositoryMock
            .Setup(r => r.GetAllAsync(null, false, It.IsAny<CancellationToken>()))
            .ReturnsAsync([]);

        // Act
        var result = await _handler.Handle(new GetTournamentsQuery(), CancellationToken.None);

        // Assert
        result.Should().BeEmpty();
        _repositoryMock.Verify(r => r.GetAllAsync(null, false, It.IsAny<CancellationToken>()), Times.Once);
    }

    private static Tournament BuildTournament(string name, Guid sportId) => new()
    {
        Id = Guid.NewGuid(),
        Name = name,
        SportId = sportId,
        ConfigurationId = Guid.NewGuid(),
        CityId = Guid.NewGuid(),
        OwnerId = "auth0|owner",
        StartDate = new DateTime(2026, 12, 4, 15, 30, 0, DateTimeKind.Utc),
        EndDate = new DateTime(2026, 12, 6, 11, 0, 0, DateTimeKind.Utc),
        CreatedAt = new DateTime(2026, 1, 1, 0, 0, 0, DateTimeKind.Utc)
    };
}
