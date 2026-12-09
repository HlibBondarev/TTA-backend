using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.Clubs.DTOs;
using TTA.BusinessLogic.Features.Clubs.Handlers;
using TTA.BusinessLogic.Features.Clubs.Queries;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Tests.Features.Clubs.Handlers;

/// <summary>
/// Unit tests for <see cref="GetClubsHandler"/>.
/// </summary>
public class GetClubsHandlerTests
{
    private readonly Mock<IClubRepository> _repositoryMock = new();
    private readonly GetClubsHandler _handler;

    public GetClubsHandlerTests()
    {
        _handler = new GetClubsHandler(_repositoryMock.Object, Mock.Of<ILogger<GetClubsHandler>>());
    }

    /// <summary>
    /// Verifies that clubs are mapped to <see cref="ClubResponse"/> records and the token is propagated.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnMappedClubs_WhenClubsExist()
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        var club = new Club
        {
            Id = Guid.NewGuid(),
            CityId = Guid.NewGuid(),
            Name = "VC Dynamo",
            CreatedAt = new DateTime(2026, 1, 1, 0, 0, 0, DateTimeKind.Utc)
        };
        _repositoryMock.Setup(r => r.GetAllAsync(cts.Token)).ReturnsAsync([club]);

        // Act
        var result = await _handler.Handle(new GetClubsQuery(), cts.Token);

        // Assert
        result.Should().ContainSingle().Which.Should().Be(new ClubResponse(club.Id, club.CityId, "VC Dynamo", club.CreatedAt));
        _repositoryMock.Verify(r => r.GetAllAsync(cts.Token), Times.Once);
    }

    /// <summary>
    /// Verifies that an empty collection is returned when no clubs exist.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnEmptyCollection_WhenNoClubsExist()
    {
        // Arrange
        _repositoryMock.Setup(r => r.GetAllAsync(It.IsAny<CancellationToken>())).ReturnsAsync([]);

        // Act
        var result = await _handler.Handle(new GetClubsQuery(), CancellationToken.None);

        // Assert
        result.Should().BeEmpty();
    }
}
