using DotNet.Testcontainers.Containers;
using FluentAssertions;

namespace TTA.Tests.Integration.Infrastructure;

/// <summary>
/// Tests for <see cref="DatabaseFixture"/> verifying deterministic PostgreSQL container disposal
/// so integration test runs do not leave stopped containers behind in Docker.
/// </summary>
[Collection("DatabaseCollection")]
public class DatabaseFixtureTests
{
    /// <summary>
    /// Verifies that <see cref="DatabaseFixture.DisposeAsync"/> disposes and removes
    /// the PostgreSQL container rather than leaving it stopped.
    /// </summary>
    [Fact]
    public async Task DisposeAsync_ShouldDisposeContainer_WhenCalledAfterInitialization()
    {
        // Arrange
        var fixture = new DatabaseFixture();
        await fixture.InitializeAsync();
        fixture.Container.State.Should().Be(TestcontainersStates.Running);

        // Act
        await fixture.DisposeAsync();

        // Assert
        Func<Task> restartDisposedContainer = () => fixture.Container.StartAsync();
        await restartDisposedContainer.Should().ThrowAsync<ObjectDisposedException>();
    }

    /// <summary>
    /// Verifies that <see cref="DatabaseFixture.DisposeAsync"/> completes cleanly
    /// when called on a fixture whose container was never started.
    /// </summary>
    [Fact]
    public async Task DisposeAsync_ShouldNotThrow_WhenContainerWasNotStarted()
    {
        // Arrange
        var fixture = new DatabaseFixture();

        // Act
        Func<Task> dispose = () => fixture.DisposeAsync();

        // Assert
        await dispose.Should().NotThrowAsync();
    }
}
