using TTA.DataAccess.Repository;

namespace TTA.DataAccess.Tests.Repository;

/// <summary>
/// Unit tests verifying that the catalog read methods of <see cref="ClubRepository"/> execute the expected SQL
/// with the expected parameters and propagate the cancellation token.
/// </summary>
public class ClubRepositoryTests : RecordingRepositoryTestBase
{
    /// <summary>
    /// Verifies that the club catalog query runs the club list statement with the cancellation token.
    /// </summary>
    [Fact]
    public async Task GetAllAsync_ShouldExecuteClubCatalogStatement()
    {
        // Arrange
        var repository = new ClubRepository(Factory);
        using var cts = new CancellationTokenSource();

        // Act
        var result = await repository.GetAllAsync(cts.Token);

        // Assert
        Assert.Empty(result);
        var command = Assert.Single(Connection.Commands);
        Assert.Equal(SqlStatements.ForClubs.GetClubs, command.Sql);
        Assert.Empty(command.Parameters);
        Assert.Equal(cts.Token, command.CancellationToken);
    }

    /// <summary>
    /// Verifies that the club lookup passes the identifier and returns null when no row exists.
    /// </summary>
    [Fact]
    public async Task GetByIdAsync_ShouldPassIdAndReturnNull_WhenClubIsMissing()
    {
        // Arrange
        var repository = new ClubRepository(Factory);
        var clubId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();

        // Act
        var result = await repository.GetByIdAsync(clubId, cts.Token);

        // Assert
        Assert.Null(result);
        var command = Assert.Single(Connection.Commands);
        Assert.Equal(SqlStatements.ForClubs.GetClubById, command.Sql);
        Assert.Equal(clubId, command.Parameters[SqlParameters.Id]);
        Assert.Equal(cts.Token, command.CancellationToken);
    }
}
