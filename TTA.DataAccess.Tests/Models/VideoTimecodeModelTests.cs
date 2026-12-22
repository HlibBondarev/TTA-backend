using TTA.DataAccess.Models;

namespace TTA.DataAccess.Tests.Models;

/// <summary>
/// Unit tests verifying that video timecodes and the clean time lock are absent by default,
/// so models created by existing clients stay unlocked and without video data.
/// </summary>
public class VideoTimecodeModelTests
{
    /// <summary>
    /// Verifies that a new game event is not protocol-locked and has no video timecode.
    /// </summary>
    [Fact]
    public void GameEvent_ShouldBeUnlockedWithoutVideoTimecode_ByDefault()
    {
        // Act
        var gameEvent = new GameEvent();

        // Assert
        Assert.False(gameEvent.IsNormalizedTimeLocked);
        Assert.Null(gameEvent.VideoTimeSec);
    }

    /// <summary>
    /// Verifies that a new match, time anchor and presence have no video data.
    /// </summary>
    [Fact]
    public void MatchTimeAnchorAndPresence_ShouldHaveNoVideoData_ByDefault()
    {
        // Act
        var match = new Match();
        var anchor = new TimeAnchor();
        var presence = new PlayerPresence();

        // Assert
        Assert.Null(match.ReviewVideoUrl);
        Assert.Null(anchor.VideoTimeSec);
        Assert.Null(presence.TimeInVideoSec);
        Assert.Null(presence.TimeOutVideoSec);
    }
}