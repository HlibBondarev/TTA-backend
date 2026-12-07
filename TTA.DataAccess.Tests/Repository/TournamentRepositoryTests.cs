using TTA.DataAccess.Repository;

namespace TTA.DataAccess.Tests.Repository;

/// <summary>
/// Unit tests verifying that the catalog read methods of <see cref="TournamentRepository"/> execute the expected SQL
/// with the expected parameters and propagate the cancellation token.
/// </summary>
public class TournamentRepositoryTests : RecordingRepositoryTestBase
{
    /// <summary>
    /// Verifies that the tournament catalog query receives the sport filter and the JIT flag.
    /// </summary>
    [Fact]
    public async Task GetAllAsync_ShouldPassSportAndJitFlag()
    {
        // Arrange
        var repository = new TournamentRepository(Factory);
        var sportId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();

        // Act
        var result = await repository.GetAllAsync(sportId, true, cts.Token);

        // Assert
        Assert.Empty(result);
        var command = Assert.Single(Connection.Commands);
        Assert.Equal(SqlStatements.ForTournaments.GetTournaments, command.Sql);
        Assert.Equal(sportId, command.Parameters[SqlParameters.SportId]);
        Assert.True(Assert.IsType<bool>(command.Parameters[SqlParameters.IncludeJit]));
        Assert.Equal(cts.Token, command.CancellationToken);
    }

    /// <summary>
    /// Verifies that the tournament catalog defaults to all sports and excludes JIT tournaments.
    /// </summary>
    [Fact]
    public async Task GetAllAsync_ShouldDefaultToNoSportFilterAndExcludeJit()
    {
        // Arrange
        var repository = new TournamentRepository(Factory);

        // Act
        await repository.GetAllAsync();

        // Assert
        var command = Assert.Single(Connection.Commands);
        Assert.Null(command.Parameters[SqlParameters.SportId]);
        Assert.False(Assert.IsType<bool>(command.Parameters[SqlParameters.IncludeJit]));
    }
}
