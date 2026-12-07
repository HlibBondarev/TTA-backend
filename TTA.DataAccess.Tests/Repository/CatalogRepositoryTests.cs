using Moq;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;
using TTA.DataAccess.Repository.Base;
using TTA.DataAccess.Tests.Repository.Fakes;

namespace TTA.DataAccess.Tests.Repository;

/// <summary>
/// Unit tests verifying that the catalog read methods of <see cref="TournamentRepository"/>,
/// <see cref="ClubRepository"/> and <see cref="TeamRepository"/> execute the expected SQL with the expected
/// parameters and propagate the cancellation token.
/// </summary>
public class CatalogRepositoryTests
{
    private readonly RecordingDbConnection _connection = new();
    private readonly IDbConnectionFactory _factory;

    public CatalogRepositoryTests()
    {
        var factoryMock = new Mock<IDbConnectionFactory>();
        factoryMock.Setup(f => f.CreateConnection()).Returns(_connection);
        _factory = factoryMock.Object;
    }

    /// <summary>
    /// Verifies that the tournament catalog query receives the sport filter and the JIT flag.
    /// </summary>
    [Fact]
    public async Task TournamentRepository_GetAllAsync_ShouldPassSportAndJitFlag()
    {
        // Arrange
        var repository = new TournamentRepository(_factory);
        var sportId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();

        // Act
        var result = await repository.GetAllAsync(sportId, true, cts.Token);

        // Assert
        Assert.Empty(result);
        var command = Assert.Single(_connection.Commands);
        Assert.Equal(SqlStatements.ForTournaments.GetTournaments, command.Sql);
        Assert.Equal(sportId, command.Parameters[SqlParameters.SportId]);
        Assert.Equal(true, command.Parameters[SqlParameters.IncludeJit]);
        Assert.Equal(cts.Token, command.CancellationToken);
    }

    /// <summary>
    /// Verifies that the tournament catalog defaults to all sports and excludes JIT tournaments.
    /// </summary>
    [Fact]
    public async Task TournamentRepository_GetAllAsync_ShouldDefaultToNoSportFilterAndExcludeJit()
    {
        // Arrange
        var repository = new TournamentRepository(_factory);

        // Act
        await repository.GetAllAsync();

        // Assert
        var command = Assert.Single(_connection.Commands);
        Assert.Null(command.Parameters[SqlParameters.SportId]);
        Assert.Equal(false, command.Parameters[SqlParameters.IncludeJit]);
    }

    /// <summary>
    /// Verifies that the club catalog query runs the club list statement with the cancellation token.
    /// </summary>
    [Fact]
    public async Task ClubRepository_GetAllAsync_ShouldExecuteClubCatalogStatement()
    {
        // Arrange
        var repository = new ClubRepository(_factory);
        using var cts = new CancellationTokenSource();

        // Act
        var result = await repository.GetAllAsync(cts.Token);

        // Assert
        Assert.Empty(result);
        var command = Assert.Single(_connection.Commands);
        Assert.Equal(SqlStatements.ForClubs.GetClubs, command.Sql);
        Assert.Empty(command.Parameters);
        Assert.Equal(cts.Token, command.CancellationToken);
    }

    /// <summary>
    /// Verifies that the club lookup passes the identifier and returns null when no row exists.
    /// </summary>
    [Fact]
    public async Task ClubRepository_GetByIdAsync_ShouldPassIdAndReturnNull_WhenClubIsMissing()
    {
        // Arrange
        var repository = new ClubRepository(_factory);
        var clubId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();

        // Act
        var result = await repository.GetByIdAsync(clubId, cts.Token);

        // Assert
        Assert.Null(result);
        var command = Assert.Single(_connection.Commands);
        Assert.Equal(SqlStatements.ForClubs.GetClubById, command.Sql);
        Assert.Equal(clubId, command.Parameters[SqlParameters.Id]);
        Assert.Equal(cts.Token, command.CancellationToken);
    }

    /// <summary>
    /// Verifies that the team catalog query receives the sport filter.
    /// </summary>
    [Fact]
    public async Task TeamRepository_GetAllAsync_ShouldPassSportFilter()
    {
        // Arrange
        var repository = new TeamRepository(_factory);
        var sportId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();

        // Act
        var result = await repository.GetAllAsync(sportId, cts.Token);

        // Assert
        Assert.Empty(result);
        var command = Assert.Single(_connection.Commands);
        Assert.Equal(SqlStatements.ForTeams.GetTeams, command.Sql);
        Assert.Equal(sportId, command.Parameters[SqlParameters.SportId]);
        Assert.Equal(cts.Token, command.CancellationToken);
    }

    /// <summary>
    /// Verifies that the team catalog passes a null sport filter by default.
    /// </summary>
    [Fact]
    public async Task TeamRepository_GetAllAsync_ShouldPassNullSportFilter_WhenNoSportIsGiven()
    {
        // Arrange
        var repository = new TeamRepository(_factory);

        // Act
        await repository.GetAllAsync();

        // Assert
        var command = Assert.Single(_connection.Commands);
        Assert.Null(command.Parameters[SqlParameters.SportId]);
    }

    /// <summary>
    /// Verifies that the tournament teams query receives the tournament identifier.
    /// </summary>
    [Fact]
    public async Task TeamRepository_GetByTournamentIdAsync_ShouldPassTournamentId()
    {
        // Arrange
        var repository = new TeamRepository(_factory);
        var tournamentId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();

        // Act
        var result = await repository.GetByTournamentIdAsync(tournamentId, cts.Token);

        // Assert
        Assert.Empty(result);
        var command = Assert.Single(_connection.Commands);
        Assert.Equal(SqlStatements.ForTeams.GetTournamentTeams, command.Sql);
        Assert.Equal(tournamentId, command.Parameters[SqlParameters.TournamentId]);
        Assert.Equal(cts.Token, command.CancellationToken);
    }

    /// <summary>
    /// Verifies that the club teams query uses the shared club parameter constant.
    /// </summary>
    [Fact]
    public async Task TeamRepository_GetByClubIdAsync_ShouldPassClubIdUsingSharedParameterName()
    {
        // Arrange
        var repository = new TeamRepository(_factory);
        var clubId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();

        // Act
        await repository.GetByClubIdAsync(clubId, cts.Token);

        // Assert
        var command = Assert.Single(_connection.Commands);
        Assert.Equal(SqlStatements.ForTeams.GetTeamsByClub, command.Sql);
        Assert.Equal(clubId, command.Parameters[SqlParameters.ClubId]);
        Assert.Equal(cts.Token, command.CancellationToken);
    }
}
