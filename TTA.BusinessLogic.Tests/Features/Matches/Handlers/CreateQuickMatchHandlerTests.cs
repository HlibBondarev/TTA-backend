using Microsoft.Extensions.Logging;
using Moq;
using Npgsql;
using System.Dynamic;
using TTA.BusinessLogic.Features.Matches.Commands;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.Matches.Handlers;
using TTA.Common.Exceptions;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;
using Match = TTA.DataAccess.Models.Match;

namespace TTA.BusinessLogic.Tests.Features.Matches.Handlers;

/// <summary>
/// Unit tests for <see cref="CreateQuickMatchHandler"/>.
/// </summary>
/// <remarks>
/// Validates business rules and orchestration logic during quick match creation, including:
/// <list type="bullet">
///   <item><description>Just-in-time user provisioning and registration in database.</description></item>
///   <item><description>Match creation on the seeded quick match sandbox and team tracking via database stored procedure using client-generated match ID.</description></item>
///   <item><description>No team access policies are granted: Quick Match write access is scoped to the match creator.</description></item>
///   <item><description>Initial starting lineup population for both Home and Guest teams up to configured lineup limits.</description></item>
///   <item><description>Compensating rollback cleanup when post-creation initialization steps fail.</description></item>
/// </list>
/// </remarks>
public class CreateQuickMatchHandlerTests
{
    /// <summary>
    /// Mock instance for managing user JIT registration and compensating deletions.
    /// </summary>
    private readonly Mock<IUserRepository> _userRepositoryMock = new();

    /// <summary>
    /// Mock instance for managing match persistence and invoking underlying stored procedures.
    /// </summary>
    private readonly Mock<IMatchRepository> _matchRepositoryMock = new();

    /// <summary>
    /// Mock instance for fetching sport configuration rules and lineup limits.
    /// </summary>
    private readonly Mock<ISportConfigurationRepository> _sportConfigurationRepositoryMock = new();

    /// <summary>
    /// Mock instance for fetching team tournament roster records.
    /// </summary>
    private readonly Mock<IRosterRepository> _rosterRepositoryMock = new();

    /// <summary>
    /// Mock instance for executing bulk copy operations into match starting lineups.
    /// </summary>
    private readonly Mock<IMatchLineupRepository> _matchLineupRepositoryMock = new();

    /// <summary>
    /// Mock logger instance for verifying diagnostic logging and error context output.
    /// </summary>
    private readonly Mock<ILogger<CreateQuickMatchHandler>> _loggerMock = new();

    /// <summary>
    /// The handler instance under test.
    /// </summary>
    private readonly CreateQuickMatchHandler _handler;

    /// <summary>
    /// Initializes a new instance of the <see cref="CreateQuickMatchHandlerTests"/> class,
    /// setting up mocked dependencies and instantiating the handler under test.
    /// </summary>
    public CreateQuickMatchHandlerTests()
    {
        _handler = new CreateQuickMatchHandler(
            _userRepositoryMock.Object,
            _matchRepositoryMock.Object,
            _sportConfigurationRepositoryMock.Object,
            _rosterRepositoryMock.Object,
            _matchLineupRepositoryMock.Object,
            _loggerMock.Object);
    }

    /// <summary>
    /// Helper factory method to construct dynamic roster item objects mimicking Dapper query projections.
    /// </summary>
    /// <param name="id">The unique identifier of the target player roster entry.</param>
    /// <returns>A dynamic <see cref="ExpandoObject"/> holding the roster identifier.</returns>
    private static dynamic CreateMockRosterItem(Guid id)
    {
        IDictionary<string, object?> expando = new ExpandoObject();
        expando["id"] = id;
        return expando;
    }

    /// <summary>
    /// Verifies successful quick match creation on behalf of the requesting user (the match creator)
    /// and starting lineup population for both Home and Guest squads when an explicit configuration ID is supplied.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldCreateQuickMatchForCreatorAndPopulateLineupsForBothTeams_WhenRequestIsValid()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        const string userId = "auth0|user123";
        const string userEmail = "user123@example.com";
        const string userName = "Test User";

        var request = new CreateQuickMatchRequest(matchId, sportId, configId, false);
        var command = new CreateQuickMatchCommand(request, userId, userEmail, userName);

        var createdMatch = new Match
        {
            Id = matchId,
            TournamentId = Guid.NewGuid(),
            HomeTeamId = Guid.NewGuid(),
            GuestTeamId = Guid.NewGuid(),
            ScheduledAt = DateTime.UtcNow,
            CreatedAt = DateTime.UtcNow
        };

        var sportConfig = new SportConfiguration
        {
            Id = configId,
            SportId = sportId,
            LineupLimit = 2
        };

        var homeRoster1Id = Guid.NewGuid();
        var homeRoster2Id = Guid.NewGuid();
        var homeRoster3Id = Guid.NewGuid();
        var mockHomeRoster = new List<dynamic>
        {
            CreateMockRosterItem(homeRoster1Id),
            CreateMockRosterItem(homeRoster2Id),
            CreateMockRosterItem(homeRoster3Id)
        };

        var guestRoster1Id = Guid.NewGuid();
        var guestRoster2Id = Guid.NewGuid();
        var mockGuestRoster = new List<dynamic>
        {
            CreateMockRosterItem(guestRoster1Id),
            CreateMockRosterItem(guestRoster2Id)
        };

        _userRepositoryMock
            .Setup(u => u.UpsertAsync(It.IsAny<User>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync((User user, CancellationToken _) => (user, false));

        _matchRepositoryMock
            .Setup(r => r.CreateQuickMatchAsync(matchId, sportId, userId, configId, false, It.IsAny<CancellationToken>()))
            .ReturnsAsync(createdMatch);

        _sportConfigurationRepositoryMock
            .Setup(c => c.GetByIdAsync(configId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(sportConfig);

        _rosterRepositoryMock
            .Setup(r => r.GetTeamRosterAsync(createdMatch.TournamentId, createdMatch.HomeTeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(mockHomeRoster);

        _rosterRepositoryMock
            .Setup(r => r.GetTeamRosterAsync(createdMatch.TournamentId, createdMatch.GuestTeamId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(mockGuestRoster);

        _matchLineupRepositoryMock
            .Setup(l => l.CopyFromRosterAsync(createdMatch.Id, It.IsAny<Guid>(), It.IsAny<IEnumerable<Guid>>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(2);

        // Act
        var result = await _handler.Handle(command, CancellationToken.None);

        // Assert
        Assert.NotNull(result);
        Assert.Equal(matchId, result.Id);
        Assert.Equal(createdMatch.TournamentId, result.TournamentId);
        Assert.Equal(createdMatch.HomeTeamId, result.HomeTeamId);
        Assert.Equal(createdMatch.GuestTeamId, result.GuestTeamId);

        // The requesting user is passed to the storage function, which records them as the match creator
        _matchRepositoryMock.Verify(
            r => r.CreateQuickMatchAsync(matchId, sportId, userId, configId, false, It.IsAny<CancellationToken>()),
            Times.Once);

        _matchLineupRepositoryMock.Verify(
            l => l.CopyFromRosterAsync(
                createdMatch.Id,
                createdMatch.HomeTeamId,
                It.Is<IEnumerable<Guid>>(ids => ids.Count() == 2 && ids.Contains(homeRoster1Id) && ids.Contains(homeRoster2Id)),
                It.IsAny<CancellationToken>()),
            Times.Once);

        _matchLineupRepositoryMock.Verify(
            l => l.CopyFromRosterAsync(
                createdMatch.Id,
                createdMatch.GuestTeamId,
                It.Is<IEnumerable<Guid>>(ids => ids.Count() == 2 && ids.Contains(guestRoster1Id) && ids.Contains(guestRoster2Id)),
                It.IsAny<CancellationToken>()),
            Times.Once);
    }

    /// <summary>
    /// Verifies that JIT user provisioning is executed when the requesting user record does not exist in the database.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldProvisionJitUser_WhenUserDoesNotExist()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        const string userId = "auth0|newuser123";
        const string userEmail = "newuser123@example.com";
        const string userName = "New User";

        var request = new CreateQuickMatchRequest(matchId, sportId, configId, false);
        var command = new CreateQuickMatchCommand(request, userId, userEmail, userName);

        var createdMatch = new Match
        {
            Id = matchId,
            TournamentId = Guid.NewGuid(),
            HomeTeamId = Guid.NewGuid(),
            GuestTeamId = Guid.NewGuid(),
            ScheduledAt = DateTime.UtcNow,
            CreatedAt = DateTime.UtcNow
        };

        var sportConfig = new SportConfiguration { Id = configId, SportId = sportId, LineupLimit = 7 };

        _userRepositoryMock
            .Setup(u => u.UpsertAsync(It.IsAny<User>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync((User user, CancellationToken _) => (user, true));

        _matchRepositoryMock
            .Setup(r => r.CreateQuickMatchAsync(matchId, sportId, userId, configId, false, It.IsAny<CancellationToken>()))
            .ReturnsAsync(createdMatch);

        _sportConfigurationRepositoryMock
            .Setup(c => c.GetByIdAsync(configId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(sportConfig);

        _rosterRepositoryMock
            .Setup(r => r.GetTeamRosterAsync(createdMatch.TournamentId, It.IsAny<Guid>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(new List<dynamic>());

        // Act
        var result = await _handler.Handle(command, CancellationToken.None);

        // Assert
        Assert.NotNull(result);

        _userRepositoryMock.Verify(
            u => u.UpsertAsync(
                It.Is<User>(user => user.Id == userId && user.Email == userEmail && user.DisplayName == userName),
                It.IsAny<CancellationToken>()),
            Times.Once);
    }

    /// <summary>
    /// Verifies that a <see cref="KeyNotFoundException" /> is thrown when database-level quick match provisioning returns null,
    /// indicating an infrastructure or stored procedure execution failure.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowKeyNotFoundException_WhenProvisioningFails()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        const string userId = "auth0|user123";
        const string userEmail = "user123@example.com";
        const string userName = "Test User";

        var request = new CreateQuickMatchRequest(matchId, sportId, configId, false);
        var command = new CreateQuickMatchCommand(request, userId, userEmail, userName);

        _userRepositoryMock
            .Setup(u => u.UpsertAsync(It.IsAny<User>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync((User user, CancellationToken _) => (user, false));

        _matchRepositoryMock
            .Setup(r => r.CreateQuickMatchAsync(matchId, sportId, userId, configId, false, It.IsAny<CancellationToken>()))
            .ReturnsAsync((Match?)null);

        // Act & Assert
        var exception = await Assert.ThrowsAsync<KeyNotFoundException>(() => _handler.Handle(command, CancellationToken.None));
        Assert.Contains(sportId.ToString(), exception.Message);
    }

    /// <summary>
    /// Verifies that a <see cref="KeyNotFoundException" /> is thrown when the target sport configuration entity is missing,
    /// and that compensating rollback triggers deletion of the created match entity without deleting an existing user.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowKeyNotFoundExceptionAndNotDeleteExistingUser_WhenSportConfigurationNotFound()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        const string userId = "auth0|user123";
        const string userEmail = "user123@example.com";
        const string userName = "Test User";

        var request = new CreateQuickMatchRequest(matchId, sportId, configId, false);
        var command = new CreateQuickMatchCommand(request, userId, userEmail, userName);

        var createdMatch = new Match
        {
            Id = matchId,
            TournamentId = Guid.NewGuid(),
            HomeTeamId = Guid.NewGuid(),
            GuestTeamId = Guid.NewGuid(),
            ScheduledAt = DateTime.UtcNow,
            CreatedAt = DateTime.UtcNow
        };

        _userRepositoryMock
            .Setup(u => u.UpsertAsync(It.IsAny<User>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync((User user, CancellationToken _) => (user, false));

        _matchRepositoryMock
            .Setup(r => r.CreateQuickMatchAsync(matchId, sportId, userId, configId, false, It.IsAny<CancellationToken>()))
            .ReturnsAsync(createdMatch);

        _sportConfigurationRepositoryMock
            .Setup(c => c.GetByIdAsync(configId, It.IsAny<CancellationToken>()))
            .ReturnsAsync((SportConfiguration?)null);

        // Act & Assert
        var exception = await Assert.ThrowsAsync<KeyNotFoundException>(() => _handler.Handle(command, CancellationToken.None));
        Assert.Contains(configId.ToString(), exception.Message);

        _matchRepositoryMock.Verify(
            m => m.DeleteAsync(createdMatch.Id, It.IsAny<CancellationToken>()),
            Times.Once);

        _userRepositoryMock.Verify(
            u => u.DeleteAsync(It.IsAny<string>(), It.IsAny<CancellationToken>()),
            Times.Never);
    }

    /// <summary>
    /// Verifies that PostgreSQL error P0005 (configuration not found or owned by another sport) is mapped to
    /// <see cref="NotFoundException"/> and that the JIT user provisioned by the request is retained.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowNotFoundExceptionAndRetainNewUser_WhenSqlStateIsP0005()
    {
        // Arrange
        var command = CreateCommand(out var userId);
        SetupNewUserAndRepositoryFailure(command, userId, "P0005");

        // Act & Assert
        await Assert.ThrowsAsync<NotFoundException>(() => _handler.Handle(command, CancellationToken.None));
        VerifyNoCleanupPerformed();
    }

    /// <summary>
    /// Verifies that PostgreSQL error P0006 (quick match sandbox not provisioned) is mapped to
    /// <see cref="ConflictException"/>, logged at Error level, and that the JIT user provisioned by the request is retained.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowConflictExceptionAndRetainNewUser_WhenSqlStateIsP0006()
    {
        // Arrange
        var command = CreateCommand(out var userId);
        SetupNewUserAndRepositoryFailure(command, userId, "P0006");

        // Act & Assert
        await Assert.ThrowsAsync<ConflictException>(() => _handler.Handle(command, CancellationToken.None));
        VerifyNoCleanupPerformed();

        _loggerMock.Verify(
            l => l.Log(
                LogLevel.Error,
                It.IsAny<EventId>(),
                It.IsAny<It.IsAnyType>(),
                It.IsAny<PostgresException>(),
                It.IsAny<Func<It.IsAnyType, Exception?, string>>()),
            Times.Once);
    }

    /// <summary>
    /// Verifies that PostgreSQL error 22004 (required identifier missing) is mapped to
    /// <see cref="BadRequestException"/> and that the JIT user provisioned by the request is retained.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowBadRequestExceptionAndRetainNewUser_WhenSqlStateIs22004()
    {
        // Arrange
        var command = CreateCommand(out var userId);
        SetupNewUserAndRepositoryFailure(command, userId, "22004");

        // Act & Assert
        await Assert.ThrowsAsync<BadRequestException>(() => _handler.Handle(command, CancellationToken.None));
        VerifyNoCleanupPerformed();
    }

    /// <summary>
    /// Verifies that an unmapped PostgreSQL error is propagated unchanged and the JIT user is retained.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldRethrowPostgresExceptionAndRetainNewUser_WhenSqlStateIsNotMapped()
    {
        // Arrange
        var command = CreateCommand(out var userId);
        SetupNewUserAndRepositoryFailure(command, userId, "P0001");

        // Act & Assert
        var exception = await Assert.ThrowsAsync<PostgresException>(() => _handler.Handle(command, CancellationToken.None));
        Assert.Equal("P0001", exception.SqlState);
        VerifyNoCleanupPerformed();
    }

    /// <summary>
    /// Verifies that a newly provisioned JIT user is retained when quick match creation returns null.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldThrowKeyNotFoundExceptionAndRetainNewUser_WhenMatchCreationReturnsNull()
    {
        // Arrange
        var command = CreateCommand(out var userId);

        _userRepositoryMock
            .Setup(u => u.UpsertAsync(It.IsAny<User>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync((User user, CancellationToken _) => (user, true));

        _matchRepositoryMock
            .Setup(r => r.CreateQuickMatchAsync(
                command.Request.Id, command.Request.SportId, userId, command.Request.ConfigurationId, false, It.IsAny<CancellationToken>()))
            .ReturnsAsync((Match?)null);

        // Act & Assert
        await Assert.ThrowsAsync<KeyNotFoundException>(() => _handler.Handle(command, CancellationToken.None));
        VerifyNoCleanupPerformed();
    }

    /// <summary>
    /// Verifies that when lineup population fails after the match was created, the compensating rollback deletes
    /// the created match but retains the newly provisioned JIT user (it may be the creator of a concurrent Quick Match).
    /// </summary>
    [Fact]
    public async Task Handle_ShouldDeleteCreatedMatchAndRetainNewUser_WhenLineupPopulationFails()
    {
        // Arrange
        var command = CreateCommand(out var userId);
        var createdMatch = new Match
        {
            Id = command.Request.Id,
            TournamentId = Guid.NewGuid(),
            HomeTeamId = Guid.NewGuid(),
            GuestTeamId = Guid.NewGuid(),
            ScheduledAt = DateTime.UtcNow,
            CreatedAt = DateTime.UtcNow
        };

        _userRepositoryMock
            .Setup(u => u.UpsertAsync(It.IsAny<User>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync((User user, CancellationToken _) => (user, true));

        _matchRepositoryMock
            .Setup(r => r.CreateQuickMatchAsync(
                command.Request.Id, command.Request.SportId, userId, command.Request.ConfigurationId, false, It.IsAny<CancellationToken>()))
            .ReturnsAsync(createdMatch);

        _sportConfigurationRepositoryMock
            .Setup(c => c.GetByIdAsync(command.Request.ConfigurationId, It.IsAny<CancellationToken>()))
            .ThrowsAsync(new InvalidOperationException("Configuration lookup failed."));

        // Act & Assert
        await Assert.ThrowsAsync<InvalidOperationException>(() => _handler.Handle(command, CancellationToken.None));

        _matchRepositoryMock.Verify(m => m.DeleteAsync(createdMatch.Id, It.IsAny<CancellationToken>()), Times.Once);
        _userRepositoryMock.Verify(u => u.DeleteAsync(It.IsAny<string>(), It.IsAny<CancellationToken>()), Times.Never);
    }

    /// <summary>
    /// Creates a quick match command for a random match, sport and configuration.
    /// </summary>
    /// <param name="userId">The identifier of the authenticated user used by the command.</param>
    /// <returns>The created command.</returns>
    private static CreateQuickMatchCommand CreateCommand(out string userId)
    {
        userId = $"auth0|{Guid.NewGuid():N}";
        var request = new CreateQuickMatchRequest(Guid.NewGuid(), Guid.NewGuid(), Guid.NewGuid(), false);
        return new CreateQuickMatchCommand(request, userId, "user@example.com", "Test User");
    }

    /// <summary>
    /// Configures the mocks so the user is newly provisioned and the repository fails with the given SQLSTATE.
    /// </summary>
    private void SetupNewUserAndRepositoryFailure(CreateQuickMatchCommand command, string userId, string sqlState)
    {
        _userRepositoryMock
            .Setup(u => u.UpsertAsync(It.IsAny<User>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync((User user, CancellationToken _) => (user, true));

        _matchRepositoryMock
            .Setup(r => r.CreateQuickMatchAsync(
                command.Request.Id, command.Request.SportId, userId, command.Request.ConfigurationId, false, It.IsAny<CancellationToken>()))
            .ThrowsAsync(new PostgresException("Quick match failure", "ERROR", "ERROR", sqlState));
    }

    /// <summary>
    /// Verifies that no compensating cleanup was performed: no match was created, so none is deleted,
    /// and the newly provisioned user is retained.
    /// </summary>
    private void VerifyNoCleanupPerformed()
    {
        _userRepositoryMock.Verify(u => u.DeleteAsync(It.IsAny<string>(), It.IsAny<CancellationToken>()), Times.Never);
        _matchRepositoryMock.Verify(m => m.DeleteAsync(It.IsAny<Guid>(), It.IsAny<CancellationToken>()), Times.Never);
    }
}
