using TTA.DataAccess.Repository;

namespace TTA.DataAccess.Tests.Repository;

/// <summary>
/// Unit tests verifying that the catalog read methods of <see cref="TeamRepository"/> execute the expected SQL
/// with the expected parameters and propagate the cancellation token.
/// </summary>
public class TeamRepositoryTests : RecordingRepositoryTestBase
{
    /// <summary>
    /// Verifies that the team catalog query receives the sport filter.
    /// </summary>
    [Fact]
    public async Task GetAllAsync_ShouldPassSportFilter()
    {
        // Arrange
        var repository = new TeamRepository(Factory);
        var sportId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();

        // Act
        var result = await repository.GetAllAsync(sportId, cts.Token);

        // Assert
        Assert.Empty(result);
        var command = Assert.Single(Connection.Commands);
        Assert.Equal(SqlStatements.ForTeams.GetTeams, command.Sql);
        Assert.Equal(sportId, command.Parameters[SqlParameters.SportId]);
        Assert.Equal(cts.Token, command.CancellationToken);
    }

    /// <summary>
    /// Verifies that the team catalog passes a null sport filter by default.
    /// </summary>
    [Fact]
    public async Task GetAllAsync_ShouldPassNullSportFilter_WhenNoSportIsGiven()
    {
        // Arrange
        var repository = new TeamRepository(Factory);

        // Act
        await repository.GetAllAsync();

        // Assert
        var command = Assert.Single(Connection.Commands);
        Assert.Null(command.Parameters[SqlParameters.SportId]);
    }

    /// <summary>
    /// Verifies that the tournament teams query receives the tournament identifier.
    /// </summary>
    [Fact]
    public async Task GetByTournamentIdAsync_ShouldPassTournamentId()
    {
        // Arrange
        var repository = new TeamRepository(Factory);
        var tournamentId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();

        // Act
        var result = await repository.GetByTournamentIdAsync(tournamentId, cts.Token);

        // Assert
        Assert.Empty(result);
        var command = Assert.Single(Connection.Commands);
        Assert.Equal(SqlStatements.ForTeams.GetTournamentTeams, command.Sql);
        Assert.Equal(tournamentId, command.Parameters[SqlParameters.TournamentId]);
        Assert.Equal(cts.Token, command.CancellationToken);
    }

    /// <summary>
    /// Verifies that the club teams query uses the shared club parameter constant.
    /// </summary>
    [Fact]
    public async Task GetByClubIdAsync_ShouldPassClubIdUsingSharedParameterName()
    {
        // Arrange
        var repository = new TeamRepository(Factory);
        var clubId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();

        // Act
        await repository.GetByClubIdAsync(clubId, cts.Token);

        // Assert
        var command = Assert.Single(Connection.Commands);
        Assert.Equal(SqlStatements.ForTeams.GetTeamsByClub, command.Sql);
        Assert.Equal(clubId, command.Parameters[SqlParameters.ClubId]);
        Assert.Equal(cts.Token, command.CancellationToken);
    }
}
