using System.Text.Json;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;

namespace TTA.DataAccess.Tests.Repository;

/// <summary>
/// Unit tests verifying that the JSON payloads of the batch upserts carry video timecodes and the clean time lock
/// under the property names read by the PostgreSQL routines, and that the cancellation token is propagated.
/// </summary>
public class VideoTimecodeRepositoryTests : RecordingRepositoryTestBase
{
    /// <summary>
    /// Verifies the clean time, lock and video timecode properties of the game event upsert payload.
    /// </summary>
    [Fact]
    public async Task UpsertGameEvents_ShouldSerializeLockAndVideoTimecode()
    {
        // Arrange
        var repository = new GameEventRepository(Factory);
        var gameEvent = new GameEvent
        {
            Id = Guid.NewGuid(),
            NormalizedMatchTime = TimeSpan.FromSeconds(75),
            IsNormalizedTimeLocked = true,
            VideoTimeSec = 91.5
        };
        using var cts = new CancellationTokenSource();

        // Act
        await repository.UpsertAsync(Guid.NewGuid(), [gameEvent], cancellationToken: cts.Token);

        // Assert
        var item = GetSinglePayloadItem(cts.Token);
        Assert.Equal("00:01:15", item.GetProperty("normalizedmatchtime").GetString());
        Assert.True(item.GetProperty("isnormalizedtimelocked").GetBoolean());
        Assert.Equal(91.5, item.GetProperty("videotimesec").GetDouble());
    }

    /// <summary>
    /// Verifies the video timecode property of the time anchor upsert payload.
    /// </summary>
    [Fact]
    public async Task UpsertTimeAnchors_ShouldSerializeVideoTimecode()
    {
        // Arrange
        var repository = new TimeAnchorRepository(Factory);
        using var cts = new CancellationTokenSource();

        // Act
        await repository.UpsertAsync([new TimeAnchor { Id = Guid.NewGuid(), VideoTimeSec = 2.25 }], cts.Token);

        // Assert
        Assert.Equal(2.25, GetSinglePayloadItem(cts.Token).GetProperty("videotimesec").GetDouble());
    }

    /// <summary>
    /// Reads the only item of the JSON array sent by the single recorded command.
    /// </summary>
    /// <param name="expectedToken">The cancellation token the command must have been executed with.</param>
    /// <returns>The payload item.</returns>
    private JsonElement GetSinglePayloadItem(CancellationToken expectedToken)
    {
        var command = Assert.Single(Connection.Commands);
        Assert.Equal(expectedToken, command.CancellationToken);
        var json = Assert.Single(command.Parameters.Values.OfType<string>());
        using var document = JsonDocument.Parse(json);

        return Assert.Single(document.RootElement.EnumerateArray().ToList()).Clone();
    }
}