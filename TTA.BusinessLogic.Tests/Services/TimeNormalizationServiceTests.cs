using FluentAssertions;
using Moq;
using TTA.BusinessLogic.Services;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Tests.Services;

/// <summary>
/// Unit tests for the <see cref="TimeNormalizationService"/> class.
/// Validates piecewise-linear timeline calculations, active segment slicing, and defensive boundary exceptions.
/// </summary>
public class TimeNormalizationServiceTests
{
    private readonly Mock<ITimeAnchorRepository> _timeAnchorRepositoryMock;
    private readonly TimeNormalizationService _service;

    private static readonly Guid TeamId = Guid.NewGuid();

    /// <summary>
    /// Initializes a new instance of the <see cref="TimeNormalizationServiceTests"/> class.
    /// Sets up the required repository mock wrapper environment.
    /// </summary>
    public TimeNormalizationServiceTests()
    {
        _timeAnchorRepositoryMock = new Mock<ITimeAnchorRepository>();
        _service = new TimeNormalizationService(_timeAnchorRepositoryMock.Object);
    }

    /// <summary>
    /// Verifies that the service calculates the correct coefficient (K) when a period flows smoothly without any stoppages.
    /// Formula verification: Nominal 8 minutes / Real 10 minutes = 0.8 coefficient.
    /// </summary>
    [Fact]
    public async Task GetNormalizedTimeCoefficientAsync_ShouldReturnCorrectCoefficient_WhenNoStoppagesExist()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        const int periodNumber = 1;
        const int nominalDurationMinutes = 8; // Standard Water Polo period rule
        var baseTime = DateTime.UtcNow;

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchPeriodDurationMinutesAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(nominalDurationMinutes);

        var anchors = new List<TimeAnchor>
        {
            new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodStart, Timestamp = baseTime },
            new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodEnd, Timestamp = baseTime.AddMinutes(10) } // Elapsed real time = 10 minutes
        };

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchAnchorsAsync(matchId, TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(anchors);

        // Act
        var result = await _service.GetNormalizedTimeCoefficientAsync(matchId, TeamId, periodNumber);

        // Assert
        // Expected K = 8 / 10 = 0.8
        result.Should().Be(0.8);
    }

    /// <summary>
    /// Verifies that the service accurately filters out dead time (stoppage segments) and computes the scale coefficient based only on active segments.
    /// Timeline: Active (0 to 4 mins = 4m) + Paused (4 to 6 mins = 2m dead) + Active (6 to 12 mins = 6m) -> Total Active Real Time = 10 minutes.
    /// Formula verification: Nominal 8 minutes / Active Real 10 minutes = 0.8 coefficient.
    /// </summary>
    [Fact]
    public async Task GetNormalizedTimeCoefficientAsync_ShouldFilterStoppages_WhenMultipleStoppagesExist()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        const int periodNumber = 1;
        const int nominalDurationMinutes = 8;
        var baseTime = DateTime.UtcNow;

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchPeriodDurationMinutesAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(nominalDurationMinutes);

        var anchors = new List<TimeAnchor>
        {
            new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodStart, Timestamp = baseTime },
            new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.StoppageStart, Timestamp = baseTime.AddMinutes(4) }, // +4 mins active
            new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.StoppageEnd, Timestamp = baseTime.AddMinutes(6) },   // +2 mins dead time (skipped)
            new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodEnd, Timestamp = baseTime.AddMinutes(12) }    // +6 mins active
        };

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchAnchorsAsync(matchId, TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(anchors);

        // Act
        var result = await _service.GetNormalizedTimeCoefficientAsync(matchId, TeamId, periodNumber);

        // Assert
        // Expected K = 8 / (4 + 6) = 8 / 10 = 0.8
        result.Should().Be(0.8);
    }

    /// <summary>
    /// Verifies that an <see cref="InvalidOperationException"/> is thrown when the nominal duration returned from the database configuration is invalid (e.g. zero or negative).
    /// </summary>
    [Theory]
    [InlineData(0)]
    [InlineData(-5)]
    public async Task GetNormalizedTimeCoefficientAsync_ShouldThrowException_WhenNominalDurationIsInvalid(int invalidDuration)
    {
        // Arrange
        var matchId = Guid.NewGuid();
        const int periodNumber = 1;

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchPeriodDurationMinutesAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(invalidDuration);

        // Act
        var act = async () => await _service.GetNormalizedTimeCoefficientAsync(matchId, TeamId, periodNumber);

        // Assert
        await act.Should().ThrowAsync<InvalidOperationException>()
            .WithMessage($"*Invalid or missing sport configuration*");
    }

    /// <summary>
    /// Verifies that an <see cref="InvalidOperationException"/> is thrown when there are fewer than two time anchors registered for the requested period.
    /// </summary>
    [Fact]
    public async Task GetNormalizedTimeCoefficientAsync_ShouldThrowException_WhenAnchorsAreInsufficient()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        const int periodNumber = 1;

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchPeriodDurationMinutesAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(8);

        var insufficientAnchors = new List<TimeAnchor>
        {
            new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodStart, Timestamp = DateTime.UtcNow }
        };

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchAnchorsAsync(matchId, TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(insufficientAnchors);

        // Act
        var act = async () => await _service.GetNormalizedTimeCoefficientAsync(matchId, TeamId, periodNumber);

        // Assert
        await act.Should().ThrowAsync<InvalidOperationException>()
            .WithMessage($"*Insufficient time anchors recorded*");
    }

    /// <summary>
    /// Verifies that the service handles division-by-zero safely and throws an exception if the timeline evaluates to zero effective active minutes.
    /// </summary>
    [Fact]
    public async Task GetNormalizedTimeCoefficientAsync_ShouldThrowException_WhenTotalEffectiveRealDurationIsZero()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        const int periodNumber = 1;
        var baseTime = DateTime.UtcNow;

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchPeriodDurationMinutesAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(8);

        // Scenario where a period ends immediately at the exact same timestamp it started (0 seconds active)
        var zeroDurationAnchors = new List<TimeAnchor>
        {
            new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodStart, Timestamp = baseTime },
            new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodEnd, Timestamp = baseTime }
        };

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchAnchorsAsync(matchId, TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(zeroDurationAnchors);

        // Act
        var act = async () => await _service.GetNormalizedTimeCoefficientAsync(matchId, TeamId, periodNumber);

        // Assert
        await act.Should().ThrowAsync<InvalidOperationException>()
            .WithMessage($"*evaluated to zero*");
    }

    /// <summary>
    /// Verifies that the service ignores malformed timeline segments where an active block does not close properly.
    /// Timeline: PeriodStart (0m) -> Malformed PeriodStart (2m) -> PeriodEnd (10m).
    /// Segment 1 (0m to 2m) is ignored because it ends with PeriodStart instead of StoppageStart/PeriodEnd.
    /// Segment 2 (2m to 10m) is accumulated (8 mins active). Nominal 8 / Active 8 = 1.0 coefficient.
    /// </summary>
    [Fact]
    public async Task GetNormalizedTimeCoefficientAsync_ShouldIgnoreInvalidSegments_WhenTimelineIsMalformed()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        const int periodNumber = 1;
        const int nominalDurationMinutes = 8;
        var baseTime = DateTime.UtcNow;

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchPeriodDurationMinutesAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(nominalDurationMinutes);

        var malformedAnchors = new List<TimeAnchor>
        {
            new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodStart, Timestamp = baseTime },
            new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodStart, Timestamp = baseTime.AddMinutes(2) }, // Malformed duplicate start boundary
            new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodEnd, Timestamp = baseTime.AddMinutes(10) }     // Valid end boundary for segment 2
        };

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchAnchorsAsync(matchId, TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(malformedAnchors);

        // Act
        var result = await _service.GetNormalizedTimeCoefficientAsync(matchId, TeamId, periodNumber);

        // Assert
        // Expected total active minutes = 8 (Segment 1 of 2 minutes is discarded). K = 8 / 8 = 1.0
        result.Should().Be(1.0);
    }

    /// <summary>
    /// Verifies that a segment opened by a valid anchor but closed by a non-closing anchor is ignored (parity with
    /// <c>public.get_team_period_active_segments</c>, which validates both ends of a segment).
    /// Timeline: PeriodStart (0m) -> StoppageEnd (2m) -> StoppageStart (6m) -> PeriodEnd (10m).
    /// Only StoppageEnd -> StoppageStart (4 minutes) is active: PeriodStart -> StoppageEnd does not close properly and
    /// StoppageStart -> PeriodEnd does not open properly. K = 8 / 4 = 2.0.
    /// </summary>
    [Fact]
    public async Task GetNormalizedTimeCoefficientAsync_ShouldIgnoreSegment_WhenClosingAnchorIsNotAnEndType()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        const int periodNumber = 1;
        var baseTime = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchPeriodDurationMinutesAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(8);

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchAnchorsAsync(matchId, TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(
            [
                new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodStart, Timestamp = baseTime },
                new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.StoppageEnd, Timestamp = baseTime.AddMinutes(2) },
                new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.StoppageStart, Timestamp = baseTime.AddMinutes(6) },
                new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodEnd, Timestamp = baseTime.AddMinutes(10) }
            ]);

        // Act
        var result = await _service.GetNormalizedTimeCoefficientAsync(matchId, TeamId, periodNumber);

        // Assert
        result.Should().Be(2.0);
    }

    /// <summary>
    /// Verifies that an unpaired timeline without any valid closing anchor (PeriodStart -> StoppageEnd) has no active
    /// segment and is rejected instead of counting the PeriodStart -> StoppageEnd interval as active play.
    /// </summary>
    [Fact]
    public async Task GetNormalizedTimeCoefficientAsync_ShouldThrowException_WhenNoValidActiveSegmentExists()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        const int periodNumber = 1;
        var baseTime = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchPeriodDurationMinutesAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(8);

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchAnchorsAsync(matchId, TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(
            [
                new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodStart, Timestamp = baseTime },
                new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.StoppageEnd, Timestamp = baseTime.AddMinutes(5) }
            ]);

        // Act
        var act = async () => await _service.GetNormalizedTimeCoefficientAsync(matchId, TeamId, periodNumber);

        // Assert
        await act.Should().ThrowAsync<InvalidOperationException>()
            .WithMessage("*evaluated to zero*");
    }

    /// <summary>
    /// Verifies that anchors sharing a timestamp are ordered closing types first, whatever order the repository returns
    /// them in, so that a simultaneous StoppageEnd / StoppageStart pair is a zero-length stoppage.
    /// Timeline: PeriodStart (0m) -> StoppageEnd (5m) + StoppageStart (5m) -> PeriodEnd (10m) => 10 active minutes, K = 0.8.
    /// </summary>
    [Fact]
    public async Task GetNormalizedTimeCoefficientAsync_ShouldOrderClosingAnchorsFirst_WhenAnchorsShareTimestamp()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        const int periodNumber = 1;
        var baseTime = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchPeriodDurationMinutesAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(8);

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchAnchorsAsync(matchId, TeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(
            [
                new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodStart, Timestamp = baseTime },
                new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.StoppageEnd, Timestamp = baseTime.AddMinutes(5) },
                new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.StoppageStart, Timestamp = baseTime.AddMinutes(5) },
                new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodEnd, Timestamp = baseTime.AddMinutes(10) }
            ]);

        // Act
        var result = await _service.GetNormalizedTimeCoefficientAsync(matchId, TeamId, periodNumber);

        // Assert
        result.Should().Be(0.8);
    }

    /// <summary>
    /// Verifies that the coefficient is computed independently per team perspective: the home team (14:00 timeline,
    /// no stoppages) and the guest team (16:00 timeline, 4-minute stoppage) of the same match produce different K values.
    /// Home: 8 / 10 = 0.8. Guest: 8 / (12 - 4) = 1.0 (a 4-minute stoppage is excluded).
    /// </summary>
    [Fact]
    public async Task GetNormalizedTimeCoefficientAsync_ShouldComputeIndependentCoefficients_ForHomeAndGuestTeams()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var homeTeamId = Guid.NewGuid();
        var guestTeamId = Guid.NewGuid();
        const int periodNumber = 1;
        var homeStart = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);
        var guestStart = new DateTime(2026, 8, 8, 16, 0, 0, DateTimeKind.Utc);

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchPeriodDurationMinutesAsync(matchId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(8);

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchAnchorsAsync(matchId, homeTeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(
            [
                new() { MatchId = matchId, TeamId = homeTeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodStart, Timestamp = homeStart },
                new() { MatchId = matchId, TeamId = homeTeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodEnd, Timestamp = homeStart.AddMinutes(10) }
            ]);

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchAnchorsAsync(matchId, guestTeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(
            [
                new() { MatchId = matchId, TeamId = guestTeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodStart, Timestamp = guestStart },
                new() { MatchId = matchId, TeamId = guestTeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.StoppageStart, Timestamp = guestStart.AddMinutes(3) },
                new() { MatchId = matchId, TeamId = guestTeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.StoppageEnd, Timestamp = guestStart.AddMinutes(7) },
                new() { MatchId = matchId, TeamId = guestTeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodEnd, Timestamp = guestStart.AddMinutes(12) }
            ]);

        // Act
        var homeK = await _service.GetNormalizedTimeCoefficientAsync(matchId, homeTeamId, periodNumber);
        var guestK = await _service.GetNormalizedTimeCoefficientAsync(matchId, guestTeamId, periodNumber);

        // Assert
        homeK.Should().Be(0.8);  // 8 nominal / 10 active
        guestK.Should().Be(1.0); // 8 nominal / (3 + 5) active
    }

    /// <summary>
    /// Verifies that the cancellation token is propagated to every repository call.
    /// </summary>
    [Fact]
    public async Task GetNormalizedTimeCoefficientAsync_ShouldPropagateCancellationToken_ToRepository()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        const int periodNumber = 1;
        var baseTime = DateTime.UtcNow;
        using var cts = new CancellationTokenSource();

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchPeriodDurationMinutesAsync(matchId, cts.Token))
            .ReturnsAsync(8);

        _timeAnchorRepositoryMock
            .Setup(r => r.GetMatchAnchorsAsync(matchId, TeamId, cts.Token))
            .ReturnsAsync(
            [
                new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodStart, Timestamp = baseTime },
                new() { MatchId = matchId, TeamId = TeamId, PeriodNumber = periodNumber, Type = TimeAnchorType.PeriodEnd, Timestamp = baseTime.AddMinutes(8) }
            ]);

        // Act
        var result = await _service.GetNormalizedTimeCoefficientAsync(matchId, TeamId, periodNumber, cts.Token);

        // Assert
        result.Should().Be(1.0);
        _timeAnchorRepositoryMock.Verify(r => r.GetMatchPeriodDurationMinutesAsync(matchId, cts.Token), Times.Once);
        _timeAnchorRepositoryMock.Verify(r => r.GetMatchAnchorsAsync(matchId, TeamId, cts.Token), Times.Once);
    }
}
