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

namespace TTA.BusinessLogic.Tests.Features.Matches.Handlers;

/// <summary>
/// Unit tests for <see cref="PublishMatchStudioHandler"/> verifying request mapping, response mapping
/// and the translation of database errors.
/// </summary>
public class PublishMatchStudioHandlerTests
{
    private const string ReviewVideoUrl = "https://video.example/studio.mp4";
    private static readonly DateTime Timestamp = new(2026, 12, 5, 14, 0, 0, DateTimeKind.Utc);

    private readonly Mock<IMatchRepository> _matchRepositoryMock = new();
    private readonly PublishMatchStudioHandler _handler;
    private readonly Guid _matchId = Guid.NewGuid();
    private readonly Guid _homeTeamId = Guid.NewGuid();
    private readonly Guid _guestTeamId = Guid.NewGuid();

    public PublishMatchStudioHandlerTests()
    {
        _handler = new PublishMatchStudioHandler(
            _matchRepositoryMock.Object,
            Mock.Of<ILogger<PublishMatchStudioHandler>>());
    }

    /// <summary>
    /// Verifies that the complete request is mapped to the publish data and passed on with the cancellation token.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldPassMappedDataToRepository()
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        var gameEvent = new CreateGameEventRequest(
            Guid.NewGuid(), Guid.NewGuid(), Guid.NewGuid(), 2, Timestamp, true,
            VideoTimeSec: 91.5, NormalizedMatchTime: TimeSpan.FromSeconds(75), IsNormalizedTimeLocked: true);
        var anchor = new CreateTimeAnchorRequest(Guid.NewGuid(), _guestTeamId, 2, TimeAnchorType.StoppageStart, Timestamp, 90);
        var presence = new CreatePlayerPresenceRequest(Guid.NewGuid(), Guid.NewGuid(), 2, Timestamp, Timestamp.AddMinutes(1), 10, 70);
        var request = new PublishMatchStudioRequest(
            [_homeTeamId, _guestTeamId], [gameEvent], [anchor], [presence], 5, 4, 26.5, ReviewVideoUrl, NormalizeTime: false);
        MatchStudioPublishData? data = null;
        _matchRepositoryMock
            .Setup(r => r.PublishMatchStudioDataAsync(_matchId, It.IsAny<MatchStudioPublishData>(), cts.Token))
            .Callback((Guid _, MatchStudioPublishData published, CancellationToken _) => data = published)
            .ReturnsAsync(new MatchStudioPublishProjection());

        // Act
        await _handler.Handle(new PublishMatchStudioCommand(_matchId, request), cts.Token);

        // Assert
        data.Should().NotBeNull();
        data!.TeamIds.Should().Equal(_homeTeamId, _guestTeamId);
        data.HomeScore.Should().Be(5);
        data.GuestScore.Should().Be(4);
        data.Temperature.Should().Be(26.5);
        data.ReviewVideoUrl.Should().Be(ReviewVideoUrl);
        data.NormalizeTime.Should().BeFalse();

        var mappedEvent = data.Events.Should().ContainSingle().Subject;
        mappedEvent.Id.Should().Be(gameEvent.Id);
        mappedEvent.MatchLineupId.Should().Be(gameEvent.MatchLineupId);
        mappedEvent.VideoTimeSec.Should().Be(91.5);
        mappedEvent.NormalizedMatchTime.Should().Be(TimeSpan.FromSeconds(75));
        mappedEvent.IsNormalizedTimeLocked.Should().BeTrue();

        var mappedAnchor = data.Anchors.Should().ContainSingle().Subject;
        mappedAnchor.Id.Should().Be(anchor.Id);
        mappedAnchor.MatchId.Should().Be(_matchId);
        mappedAnchor.TeamId.Should().Be(_guestTeamId);
        mappedAnchor.VideoTimeSec.Should().Be(90);

        var mappedPresence = data.Presences.Should().ContainSingle().Subject;
        mappedPresence.Id.Should().Be(presence.Id);
        mappedPresence.TimeInVideoSec.Should().Be(10);
        mappedPresence.TimeOutVideoSec.Should().Be(70);
    }

    /// <summary>
    /// Verifies that the publish summary of the repository is returned together with the published teams.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnPublishSummary()
    {
        // Arrange
        var projection = new MatchStudioPublishProjection
        {
            SyncedEventIds = [Guid.NewGuid(), Guid.NewGuid()],
            SyncedAnchorIds = [Guid.NewGuid()],
            SyncedPresenceIds = [Guid.NewGuid()],
            NormalizedTeamIds = [_homeTeamId],
            HomeScore = 7,
            GuestScore = 6,
            ReviewVideoUrl = ReviewVideoUrl
        };
        _matchRepositoryMock
            .Setup(r => r.PublishMatchStudioDataAsync(_matchId, It.IsAny<MatchStudioPublishData>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(projection);

        // Act
        var result = await _handler.Handle(CreateCommand(), CancellationToken.None);

        // Assert
        result.Should().BeEquivalentTo(new PublishMatchStudioResponse(
            _matchId, [_homeTeamId], [_homeTeamId], projection.SyncedEventIds, projection.SyncedAnchorIds,
            projection.SyncedPresenceIds, 7, 6, ReviewVideoUrl));
    }

    /// <summary>
    /// Verifies that a missing match is reported as <see cref="NotFoundException"/>.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowNotFoundException_WhenDatabaseReportsMissingMatch()
    {
        // Arrange
        var databaseError = SetupDatabaseError("P0002", "Match not found.");

        // Act
        var act = () => _handler.Handle(CreateCommand(), CancellationToken.None);

        // Assert
        var assertion = await act.Should().ThrowAsync<NotFoundException>().WithMessage($"*{_matchId}*");
        assertion.Which.InnerException.Should().BeSameAs(databaseError);
    }

    /// <summary>
    /// Verifies that business rule and constraint violations are reported as <see cref="ConflictException"/>,
    /// and that only the message of a business rule is exposed to the caller.
    /// </summary>
    /// <param name="sqlState">The SQLSTATE of the database error.</param>
    /// <param name="exposesDatabaseMessage">Whether the database message is expected in the exception.</param>
    [Theory]
    [InlineData("P0001", true)]
    [InlineData("23503", false)]
    [InlineData("23514", false)]
    public async Task Handle_ShouldThrowConflictException_WhenDatabaseRejectsPayload(string sqlState, bool exposesDatabaseMessage)
    {
        // Arrange
        const string databaseMessage = "Raw database message.";
        var databaseError = SetupDatabaseError(sqlState, databaseMessage);

        // Act
        var act = () => _handler.Handle(CreateCommand(), CancellationToken.None);

        // Assert
        var exception = (await act.Should().ThrowAsync<ConflictException>()).Which;
        exception.InnerException.Should().BeSameAs(databaseError);
        exception.Message.Equals(databaseMessage, StringComparison.Ordinal).Should().Be(exposesDatabaseMessage);
    }

    /// <summary>
    /// Verifies that an unexpected database error is not disguised as a domain error.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldPropagateDatabaseError_WhenItIsUnexpected()
    {
        // Arrange
        var databaseError = SetupDatabaseError("57014", "Query canceled.");

        // Act
        var act = () => _handler.Handle(CreateCommand(), CancellationToken.None);

        // Assert
        (await act.Should().ThrowAsync<PostgresException>()).Which.Should().BeSameAs(databaseError);
    }

    private PublishMatchStudioCommand CreateCommand() => new(_matchId, new PublishMatchStudioRequest([_homeTeamId], [], [], []));

    private PostgresException SetupDatabaseError(string sqlState, string message)
    {
        var exception = new PostgresException(message, "ERROR", "ERROR", sqlState);
        _matchRepositoryMock
            .Setup(r => r.PublishMatchStudioDataAsync(_matchId, It.IsAny<MatchStudioPublishData>(), It.IsAny<CancellationToken>()))
            .ThrowsAsync(exception);

        return exception;
    }
}