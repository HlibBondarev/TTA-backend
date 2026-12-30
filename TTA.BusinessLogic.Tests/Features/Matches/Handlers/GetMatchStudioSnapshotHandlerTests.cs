using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.Matches.Handlers;
using TTA.BusinessLogic.Features.Matches.Queries;
using TTA.Common.Exceptions;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Repository.Api;
using TTA.DataAccess.Repository.Projections;

namespace TTA.BusinessLogic.Tests.Features.Matches.Handlers;

/// <summary>
/// Unit tests for <see cref="GetMatchStudioSnapshotHandler"/> verifying dual-team projection mapping,
/// empty lineup handling and not-found behavior.
/// </summary>
public class GetMatchStudioSnapshotHandlerTests
{
    private const string ReviewVideoUrl = "https://video.example/studio.mp4";

    private readonly Mock<IMatchRepository> _matchRepositoryMock = new();
    private readonly GetMatchStudioSnapshotHandler _handler;
    private readonly GetMatchStudioSnapshotQuery _query = new(Guid.NewGuid());

    public GetMatchStudioSnapshotHandlerTests()
    {
        _handler = new GetMatchStudioSnapshotHandler(
            _matchRepositoryMock.Object,
            Mock.Of<ILogger<GetMatchStudioSnapshotHandler>>());
    }

    /// <summary>
    /// Verifies that the context, both lineups, the event definitions and their pairs are mapped to the response,
    /// and that the cancellation token reaches the repository.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnMappedSnapshot_WhenMatchExists()
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        var context = BuildContext();
        var homePlayer = BuildPlayer(7);
        var guestPlayers = new[] { BuildPlayer(1) with { IsGoalkeeper = true }, BuildPlayer(13) };
        var definition = new MatchAnalysisEventDefinitionProjection(
            Guid.NewGuid(), "Own Goal", "OG", false, true, 1, 0, null, IsTeamEvent: true, PossessionChange.Lost, IsOwnGoal: true);
        var pairs = new[]
        {
            new MatchAnalysisEventDefinitionPairProjection(Guid.NewGuid(), definition.Id, true, false, false),
            new MatchAnalysisEventDefinitionPairProjection(definition.Id, Guid.NewGuid(), false, true, false),
            new MatchAnalysisEventDefinitionPairProjection(Guid.NewGuid(), Guid.NewGuid(), false, false, true)
        };
        _matchRepositoryMock
            .Setup(r => r.GetMatchStudioSnapshotAsync(_query.MatchId, cts.Token))
            .ReturnsAsync(new MatchStudioSnapshotProjection(context, [homePlayer], guestPlayers, [definition], pairs));

        // Act
        var result = await _handler.Handle(_query, cts.Token);

        // Assert
        result.Match.Should().Be(new MatchAnalysisMatchResponse(
            context.MatchId, context.TournamentId, "Super League", context.ScheduledAt, "M-1", "Main Pool", 24.5, 5, 4, ReviewVideoUrl));
        result.Teams.Should().Be(new MatchStudioTeamsResponse(
            new MatchAnalysisTeamResponse(context.HomeTeamId, "Home FC"),
            new MatchAnalysisTeamResponse(context.GuestTeamId, "Guest FC")));
        result.Sport.Should().Be(new MatchAnalysisSportResponse(context.SportId, "Water Polo", "WP"));
        result.SportConfiguration.Should().Be(new MatchAnalysisSportConfigurationResponse(
            context.ConfigurationId, true, 4, 8, "25x20 sq.m.", 16, 15, 7, 25m, 20m, 3, "<svg>playground</svg>", "<svg>shotmap</svg>"));
        result.HomeLineup.Should().Equal(new MatchAnalysisLineupPlayerResponse(
            homePlayer.Id, homePlayer.PlayerRosterId, "First7", "Last7", 7, homePlayer.PositionId, "Driver", "D", IsGoalkeeper: false));
        result.GuestLineup.Select(p => (p.Id, p.IsGoalkeeper)).Should().Equal((guestPlayers[0].Id, true), (guestPlayers[1].Id, false));
        result.EventDefinitions.Should().Equal(new MatchAnalysisEventDefinitionResponse(
            definition.Id, "Own Goal", "OG", false, true, 1, 0, null, IsTeamEvent: true, PossessionChange.Lost, IsOwnGoal: true));
        result.EventDefinitionPairs.Should().Equal(pairs.Select(p => new MatchAnalysisEventDefinitionPairResponse(
            p.FirstEventDefinitionId, p.SecondEventDefinitionId, p.SyncFieldMirrored, p.SyncShotLocation, p.InferByProximity)));
    }

    /// <summary>
    /// Verifies that a team without lineup entries yields an empty collection and not an error.
    /// </summary>
    /// <param name="homeCount">The number of home lineup entries.</param>
    /// <param name="guestCount">The number of guest lineup entries.</param>
    [Theory]
    [InlineData(1, 0)]
    [InlineData(0, 1)]
    [InlineData(0, 0)]
    public async Task Handle_ShouldReturnEmptyLineups_WhenTeamsHaveNoLineupEntries(int homeCount, int guestCount)
    {
        // Arrange
        _matchRepositoryMock
            .Setup(r => r.GetMatchStudioSnapshotAsync(_query.MatchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(new MatchStudioSnapshotProjection(
                BuildContext(),
                [.. Enumerable.Range(1, homeCount).Select(BuildPlayer)],
                [.. Enumerable.Range(1, guestCount).Select(BuildPlayer)],
                [],
                []));

        // Act
        var result = await _handler.Handle(_query, CancellationToken.None);

        // Assert
        result.HomeLineup.Should().NotBeNull().And.HaveCount(homeCount);
        result.GuestLineup.Should().NotBeNull().And.HaveCount(guestCount);
    }

    /// <summary>
    /// Verifies that <see cref="NotFoundException"/> is thrown when the match does not exist.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowNotFoundException_WhenSnapshotIsNull()
    {
        // Arrange
        _matchRepositoryMock
            .Setup(r => r.GetMatchStudioSnapshotAsync(_query.MatchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync((MatchStudioSnapshotProjection?)null);

        // Act
        var act = () => _handler.Handle(_query, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<NotFoundException>().WithMessage($"*{_query.MatchId}*");
    }

    private MatchAnalysisContextProjection BuildContext() => new(
        _query.MatchId, Guid.NewGuid(), "Super League", DateTime.UtcNow, "M-1", "Main Pool", 24.5, 5, 4,
        Guid.NewGuid(), "Home FC", Guid.NewGuid(), "Guest FC",
        Guid.NewGuid(), "Water Polo", "WP",
        Guid.NewGuid(), true, 4, 8, "25x20 sq.m.", 16, 15, 7,
        "<svg>playground</svg>", "<svg>shotmap</svg>", 25m, 20m, 3, ReviewVideoUrl);

    private static MatchAnalysisLineupProjection BuildPlayer(int number) =>
        new(Guid.NewGuid(), Guid.NewGuid(), $"First{number}", $"Last{number}", number, Guid.NewGuid(), "Driver", "D", IsGoalkeeper: false);
}