using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.PlayerPresences.Handlers;
using TTA.BusinessLogic.Features.PlayerPresences.Queries;
using TTA.BusinessLogic.Services.Api;
using TTA.DataAccess.Repository.Api;
using TTA.DataAccess.Repository.Projections;

namespace TTA.BusinessLogic.Tests.Features.PlayerPresences.Handlers;

/// <summary>
/// Unit tests for the <see cref="GetPlayersTimeInMatchQueryHandler"/> class.
/// Validates database projection aggregation, analytical mathematical equations, and mapping logic.
/// </summary>
public class GetPlayersTimeInMatchQueryHandlerTests
{
    private readonly Mock<IPlayerPresenceRepository> _playerPresenceRepositoryMock;
    private readonly Mock<ITimeNormalizationService> _timeNormalizationServiceMock;
    private readonly Mock<ILogger<GetPlayersTimeInMatchQueryHandler>> _loggerMock;
    private readonly GetPlayersTimeInMatchQueryHandler _handler;

    /// <summary>
    /// Initializes a new instance of the <see cref="GetPlayersTimeInMatchQueryHandlerTests"/> class.
    /// Sets up required mock instances and instantiates the target system handler under test.
    /// </summary>
    public GetPlayersTimeInMatchQueryHandlerTests()
    {
        _playerPresenceRepositoryMock = new Mock<IPlayerPresenceRepository>();
        _timeNormalizationServiceMock = new Mock<ITimeNormalizationService>();
        _loggerMock = new Mock<ILogger<GetPlayersTimeInMatchQueryHandler>>();

        _handler = new GetPlayersTimeInMatchQueryHandler(
            _playerPresenceRepositoryMock.Object,
            _timeNormalizationServiceMock.Object,
            _loggerMock.Object
        );
    }

    /// <summary>
    /// Verifies that the handler yields an empty collection cleanly when the repository layer returns no matching rows.
    /// </summary>
    [Fact]
    public async Task Handle_Should_ReturnEmptyCollection_When_NoProjectionsFound()
    {
        // Arrange
        var query = new GetPlayersTimeInMatchQuery(Guid.NewGuid(), Guid.NewGuid());

        _playerPresenceRepositoryMock
            .Setup(r => r.GetPlayersDirtyTimeByPeriodAsync(query.MatchId, query.TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(Enumerable.Empty<PlayersDirtyTimeByPeriodProjection>());

        // Act
        var result = await _handler.Handle(query, CancellationToken.None);

        // Assert
        result.Should().BeEmpty();

        _timeNormalizationServiceMock
            .Verify(s => s.GetNormalizedTimeCoefficientAsync(It.IsAny<Guid>(), It.IsAny<Guid>(), It.IsAny<int>(), It.IsAny<CancellationToken>()), Times.Never);
    }

    /// <summary>
    /// Verifies that the handler correctly groups rows by player, requests period coefficients, 
    /// processes the time transformation equation, and accurately sums metrics across multiple periods.
    /// </summary>
    [Fact]
    public async Task Handle_Should_CalculateCorrectAggregatedTimes_When_ProjectionsExist()
    {
        // Arrange
        var query = new GetPlayersTimeInMatchQuery(Guid.NewGuid(), Guid.NewGuid());
        var playerLineupIdA = Guid.NewGuid();
        var playerLineupIdB = Guid.NewGuid();

        // Projections setup: 
        // Player A played in Period 1 (300s) and Period 2 (200s)
        // Player B played only in Period 1 (150s)
        var databaseProjections = new List<PlayersDirtyTimeByPeriodProjection>
        {
            new(playerLineupIdA, 1, 300.0),
            new(playerLineupIdA, 2, 200.0),
            new(playerLineupIdB, 1, 150.0)
        };

        _playerPresenceRepositoryMock
            .Setup(r => r.GetPlayersDirtyTimeByPeriodAsync(query.MatchId, query.TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(databaseProjections);

        // Scale coefficients setup: Period 1 K = 0.8, Period 2 K = 1.2
        _timeNormalizationServiceMock
            .Setup(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 1, It.IsAny<CancellationToken>()))
            .ReturnsAsync(0.8);

        _timeNormalizationServiceMock
            .Setup(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 2, It.IsAny<CancellationToken>()))
            .ReturnsAsync(1.2);

        // Act
        var result = (await _handler.Handle(query, CancellationToken.None)).ToList();

        // Assert
        result.Should().HaveCount(2);

        // Verify Player A Calculations:
        // Dirty time: 300 + 200 = 500 seconds
        // Clean time: (300 * 0.8) + (200 * 1.2) = 240 + 240 = 480 seconds
        var playerResultA = result.SingleOrDefault(r => r.MatchLineupId == playerLineupIdA);
        playerResultA.Should().NotBeNull();
        playerResultA!.DirtyTimeInMatch.Should().Be(TimeSpan.FromSeconds(500));
        playerResultA.CleanTimeInMatch.Should().Be(TimeSpan.FromSeconds(480));

        // Verify Player B Calculations:
        // Dirty time: 150 seconds
        // Clean time: 150 * 0.8 = 120 seconds
        var playerResultB = result.SingleOrDefault(r => r.MatchLineupId == playerLineupIdB);
        playerResultB.Should().NotBeNull();
        playerResultB!.DirtyTimeInMatch.Should().Be(TimeSpan.FromSeconds(150));
        playerResultB.CleanTimeInMatch.Should().Be(TimeSpan.FromSeconds(120));

        // Verify service optimization: coefficient methods are hit exactly once per distinct period index
        _timeNormalizationServiceMock.Verify(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 1, It.IsAny<CancellationToken>()), Times.Once);
        _timeNormalizationServiceMock.Verify(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 2, It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies the clean-time contract for a player present for the whole of all 4 periods of an 8-minute-period match
    /// with arbitrary (unequal) stoppages: the repository returns the stoppage-excluded active seconds of each period,
    /// each period coefficient is K = 8 / active minutes, so the clean time is exactly 00:32:00 while the dirty time is the
    /// total active real time.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnNominalMatchDurationAsCleanTime_WhenPlayerIsPresentForAllActiveSegments()
    {
        // Arrange
        const int nominalPeriodMinutes = 8;
        var query = new GetPlayersTimeInMatchQuery(Guid.NewGuid(), Guid.NewGuid());
        var playerLineupId = Guid.NewGuid();
        var activeSecondsByPeriod = new Dictionary<int, double>
        {
            [1] = 613.25,
            [2] = 540.0,
            [3] = 702.5,
            [4] = 480.0
        };

        _playerPresenceRepositoryMock
            .Setup(r => r.GetPlayersDirtyTimeByPeriodAsync(query.MatchId, query.TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(activeSecondsByPeriod.Select(p => new PlayersDirtyTimeByPeriodProjection(playerLineupId, p.Key, p.Value)).ToList());

        foreach (var (periodNumber, activeSeconds) in activeSecondsByPeriod)
        {
            _timeNormalizationServiceMock
                .Setup(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, periodNumber, It.IsAny<CancellationToken>()))
                .ReturnsAsync(nominalPeriodMinutes / (activeSeconds / 60.0));
        }

        // Act
        var result = (await _handler.Handle(query, CancellationToken.None)).Single();

        // Assert
        result.MatchLineupId.Should().Be(playerLineupId);
        result.CleanTimeInMatch.Should().BeCloseTo(TimeSpan.FromMinutes(32), TimeSpan.FromMilliseconds(1));
        result.DirtyTimeInMatch.Should().BeCloseTo(TimeSpan.FromSeconds(activeSecondsByPeriod.Values.Sum()), TimeSpan.FromMilliseconds(1));
    }

    /// <summary>
    /// Verifies that the handler gracefully degrades and falls back to raw linear time for a specific period
    /// if the <see cref="ITimeNormalizationService"/> throws an exception during coefficient pre-fetching loops.
    /// </summary>
    [Fact]
    public async Task Handle_Should_FallbackToRawLinearTime_When_NormalizationServiceThrowsException()
    {
        // Arrange
        var query = new GetPlayersTimeInMatchQuery(Guid.NewGuid(), Guid.NewGuid());
        var playerLineupId = Guid.NewGuid();

        // Setup mock to return a single track record
        var databaseProjections = new List<PlayersDirtyTimeByPeriodProjection>
        {
            new(playerLineupId, 1, 300.0)
        };

        _playerPresenceRepositoryMock
            .Setup(r => r.GetPlayersDirtyTimeByPeriodAsync(query.MatchId, query.TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(databaseProjections);

        // Simulate service failure (e.g., missing anchors or division by zero condition)
        _timeNormalizationServiceMock
            .Setup(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 1, It.IsAny<CancellationToken>()))
            .ThrowsAsync(new InvalidOperationException("Missing matching time anchors for the specified period."));

        // Act
        var result = (await _handler.Handle(query, CancellationToken.None)).ToList();

        // Assert
        result.Should().HaveCount(1);

        var playerResult = result.Single();
        playerResult.MatchLineupId.Should().Be(playerLineupId);
        playerResult.DirtyTimeInMatch.Should().Be(TimeSpan.FromSeconds(300));

        // Due to the catch block, coefficient mapping is missing, triggering a 1:1 raw fallback calculation step
        playerResult.CleanTimeInMatch.Should().Be(TimeSpan.FromSeconds(300));

        _timeNormalizationServiceMock.Verify(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 1, It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that the handler accurately aggregates performance records in a mixed scenario where one match period 
    /// normalizes successfully and another period throws an exception, confirming partial fallback and accumulation stability.
    /// </summary>
    [Fact]
    public async Task Handle_Should_CalculateMixedTimes_When_OnePeriodSucceedsAndAnotherThrows()
    {
        // Arrange
        var query = new GetPlayersTimeInMatchQuery(Guid.NewGuid(), Guid.NewGuid());
        var playerLineupId = Guid.NewGuid();

        // Setup mock projections: Player A plays in Period 1 (300s) and Period 2 (200s)
        var databaseProjections = new List<PlayersDirtyTimeByPeriodProjection>
        {
            new(playerLineupId, 1, 300.0),
            new(playerLineupId, 2, 200.0)
        };

        _playerPresenceRepositoryMock
            .Setup(r => r.GetPlayersDirtyTimeByPeriodAsync(query.MatchId, query.TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(databaseProjections);

        // Period 1 succeeds with an analytical coefficient K = 0.8
        _timeNormalizationServiceMock
            .Setup(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 1, It.IsAny<CancellationToken>()))
            .ReturnsAsync(0.8);

        // Period 2 throws an exception simulating missing anchors or configuration errors
        _timeNormalizationServiceMock
            .Setup(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 2, It.IsAny<CancellationToken>()))
            .ThrowsAsync(new InvalidOperationException("Missing matching anchors for period 2."));

        // Act
        var result = (await _handler.Handle(query, CancellationToken.None)).ToList();

        // Assert
        result.Should().HaveCount(1);

        // Verify Mixed Partial Accumulation Calculations:
        // Total Dirty time: 300 + 200 = 500 seconds
        // Total Clean time: (300 * 0.8) + (200 raw 1:1 fallback) = 240 + 200 = 440 seconds
        var playerResult = result.Single();
        playerResult.MatchLineupId.Should().Be(playerLineupId);
        playerResult.DirtyTimeInMatch.Should().Be(TimeSpan.FromSeconds(500));
        playerResult.CleanTimeInMatch.Should().Be(TimeSpan.FromSeconds(440));

        _timeNormalizationServiceMock.Verify(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 1, It.IsAny<CancellationToken>()), Times.Once);
        _timeNormalizationServiceMock.Verify(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 2, It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that clean time is computed from the coefficient of the requested team perspective only:
    /// the same dirty time yields different clean times for the home and guest teams of the same match.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldUseTeamScopedCoefficients_ForHomeAndGuestTeams()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var homeTeamId = Guid.NewGuid();
        var guestTeamId = Guid.NewGuid();
        var homeLineupId = Guid.NewGuid();
        var guestLineupId = Guid.NewGuid();

        _playerPresenceRepositoryMock
            .Setup(r => r.GetPlayersDirtyTimeByPeriodAsync(matchId, homeTeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync([new PlayersDirtyTimeByPeriodProjection(homeLineupId, 1, 300.0)]);
        _playerPresenceRepositoryMock
            .Setup(r => r.GetPlayersDirtyTimeByPeriodAsync(matchId, guestTeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync([new PlayersDirtyTimeByPeriodProjection(guestLineupId, 1, 300.0)]);

        _timeNormalizationServiceMock
            .Setup(s => s.GetNormalizedTimeCoefficientAsync(matchId, homeTeamId, 1, It.IsAny<CancellationToken>()))
            .ReturnsAsync(0.8);
        _timeNormalizationServiceMock
            .Setup(s => s.GetNormalizedTimeCoefficientAsync(matchId, guestTeamId, 1, It.IsAny<CancellationToken>()))
            .ReturnsAsync(1.2);

        // Act
        var homeResult = (await _handler.Handle(new GetPlayersTimeInMatchQuery(matchId, homeTeamId), CancellationToken.None)).Single();
        var guestResult = (await _handler.Handle(new GetPlayersTimeInMatchQuery(matchId, guestTeamId), CancellationToken.None)).Single();

        // Assert
        homeResult.CleanTimeInMatch.Should().Be(TimeSpan.FromSeconds(240));
        guestResult.CleanTimeInMatch.Should().Be(TimeSpan.FromSeconds(360));
        homeResult.DirtyTimeInMatch.Should().Be(guestResult.DirtyTimeInMatch);
    }

    /// <summary>
    /// Verifies that the cancellation token is forwarded to the normalization service.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldPropagateCancellationToken_ToNormalizationService()
    {
        // Arrange
        var query = new GetPlayersTimeInMatchQuery(Guid.NewGuid(), Guid.NewGuid());
        using var cts = new CancellationTokenSource();

        _playerPresenceRepositoryMock
            .Setup(r => r.GetPlayersDirtyTimeByPeriodAsync(query.MatchId, query.TeamId, cts.Token))
            .ReturnsAsync([new PlayersDirtyTimeByPeriodProjection(Guid.NewGuid(), 1, 100.0)]);

        _timeNormalizationServiceMock
            .Setup(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 1, cts.Token))
            .ReturnsAsync(1.0);

        // Act
        await _handler.Handle(query, cts.Token);

        // Assert
        _timeNormalizationServiceMock.Verify(
            s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 1, cts.Token),
            Times.Once);
    }

    /// <summary>
    /// Verifies that a cancellation raised while resolving coefficients is rethrown instead of being swallowed by the
    /// raw-time fallback path.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldRethrowOperationCanceledException_WhenCancellationIsRequested()
    {
        // Arrange
        var query = new GetPlayersTimeInMatchQuery(Guid.NewGuid(), Guid.NewGuid());
        using var cts = new CancellationTokenSource();

        _playerPresenceRepositoryMock
            .Setup(r => r.GetPlayersDirtyTimeByPeriodAsync(query.MatchId, query.TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync([new PlayersDirtyTimeByPeriodProjection(Guid.NewGuid(), 1, 100.0)]);

        _timeNormalizationServiceMock
            .Setup(s => s.GetNormalizedTimeCoefficientAsync(query.MatchId, query.TeamId, 1, It.IsAny<CancellationToken>()))
            .Returns(async () =>
            {
                await cts.CancelAsync();
                cts.Token.ThrowIfCancellationRequested();
                return 1.0;
            });

        // Act
        var act = async () => await _handler.Handle(query, cts.Token);

        // Assert
        await act.Should().ThrowAsync<OperationCanceledException>();
    }
}
