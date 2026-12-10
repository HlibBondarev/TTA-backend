using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Services;
using TTA.BusinessLogic.Services.Api;
using TTA.Common.Enums;
using TTA.Common.Exceptions;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;
using Match = TTA.DataAccess.Models.Match;

namespace TTA.BusinessLogic.Tests.Services;

/// <summary>
/// Unit tests for <see cref="MatchAccessService"/>.
/// Covers the centralized write-authorization matrix: official tournaments are managed by their owner or a Global Admin,
/// JIT Quick Matches by their creator or a Global Admin, and team-level Editor policies grant no write access.
/// </summary>
public class MatchAccessServiceTests
{
    private const string OwnerId = "auth0|tournament-owner";
    private const string CreatorId = "auth0|quick-match-creator";
    private const string AdminId = "auth0|global-admin";
    private const string StrangerId = "auth0|stranger";

    private readonly Mock<IAccessService> _accessServiceMock = new();
    private readonly Mock<IMatchRepository> _matchRepositoryMock = new();
    private readonly Mock<ITournamentRepository> _tournamentRepositoryMock = new();
    private readonly MatchAccessService _service;

    /// <summary>
    /// Initializes a new instance of the <see cref="MatchAccessServiceTests"/> class.
    /// Only <see cref="AdminId"/> holds an active Global FullControl policy.
    /// </summary>
    public MatchAccessServiceTests()
    {
        _accessServiceMock
            .Setup(a => a.HasAccessAsync(AdminId, AppRole.FullControl, TargetScope.Global, null, It.IsAny<CancellationToken>()))
            .ReturnsAsync(true);

        _service = new MatchAccessService(
            _accessServiceMock.Object,
            _matchRepositoryMock.Object,
            _tournamentRepositoryMock.Object,
            Mock.Of<ILogger<MatchAccessService>>());
    }

    #region IsGlobalAdminAsync

    /// <summary>
    /// Verifies that an active Global FullControl policy identifies a Global Admin.
    /// </summary>
    [Fact]
    public async Task IsGlobalAdminAsync_ShouldReturnTrue_WhenUserHasGlobalFullControl()
    {
        // Act
        var result = await _service.IsGlobalAdminAsync(AdminId);

        // Assert
        result.Should().BeTrue();
    }

    /// <summary>
    /// Verifies that a user without a Global FullControl policy is not a Global Admin.
    /// </summary>
    [Fact]
    public async Task IsGlobalAdminAsync_ShouldReturnFalse_WhenUserHasNoGlobalPolicy()
    {
        // Act
        var result = await _service.IsGlobalAdminAsync(StrangerId);

        // Assert
        result.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that a missing user identifier is rejected without querying the policy store.
    /// </summary>
    /// <param name="userId">The blank user identifier.</param>
    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    public async Task IsGlobalAdminAsync_ShouldReturnFalseWithoutPolicyLookup_WhenUserIdIsBlank(string userId)
    {
        // Act
        var result = await _service.IsGlobalAdminAsync(userId);

        // Assert
        result.Should().BeFalse();
        _accessServiceMock.Verify(
            a => a.HasAccessAsync(It.IsAny<string>(), It.IsAny<AppRole>(), It.IsAny<TargetScope>(), It.IsAny<Guid?>(), It.IsAny<CancellationToken>()),
            Times.Never);
    }

    #endregion

    #region CanManageTournamentAsync

    /// <summary>
    /// Verifies the tournament matrix: the owner and a Global Admin may manage, anyone else may not.
    /// </summary>
    /// <param name="userId">The current user.</param>
    /// <param name="expected">The expected decision.</param>
    [Theory]
    [InlineData(OwnerId, true)]
    [InlineData(AdminId, true)]
    [InlineData(StrangerId, false)]
    public async Task CanManageTournamentAsync_ShouldFollowOwnerOrAdminRule(string userId, bool expected)
    {
        // Arrange
        var tournament = CreateTournament(isJit: false);

        // Act
        var result = await _service.CanManageTournamentAsync(userId, tournament);

        // Assert
        result.Should().Be(expected);
    }

    /// <summary>
    /// Verifies that a team-level Editor policy (former TeamEditor access) grants no tournament write access.
    /// </summary>
    [Fact]
    public async Task CanManageTournamentAsync_ShouldReturnFalse_WhenUserIsOnlyTeamEditor()
    {
        // Arrange
        var tournament = CreateTournament(isJit: false);
        _accessServiceMock
            .Setup(a => a.HasAccessAsync(StrangerId, AppRole.Editor, TargetScope.Team, It.IsAny<Guid?>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(true);

        // Act
        var result = await _service.CanManageTournamentAsync(StrangerId, tournament);

        // Assert
        result.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that the owner check is ordinal (case-sensitive) and does not need a policy lookup.
    /// </summary>
    [Fact]
    public async Task CanManageTournamentAsync_ShouldCompareOwnerOrdinally()
    {
        // Arrange
        var tournament = CreateTournament(isJit: false);

        // Act
        var ownerResult = await _service.CanManageTournamentAsync(OwnerId, tournament);
        var differentCaseResult = await _service.CanManageTournamentAsync(OwnerId.ToUpperInvariant(), tournament);

        // Assert
        ownerResult.Should().BeTrue();
        differentCaseResult.Should().BeFalse();
        _accessServiceMock.Verify(
            a => a.HasAccessAsync(OwnerId, It.IsAny<AppRole>(), It.IsAny<TargetScope>(), It.IsAny<Guid?>(), It.IsAny<CancellationToken>()),
            Times.Never);
    }

    #endregion

    #region CanManageMatchAsync

    /// <summary>
    /// Verifies the official-match matrix: the tournament owner and a Global Admin may modify, anyone else may not.
    /// </summary>
    /// <param name="userId">The current user.</param>
    /// <param name="expected">The expected decision.</param>
    [Theory]
    [InlineData(OwnerId, true)]
    [InlineData(AdminId, true)]
    [InlineData(StrangerId, false)]
    public async Task CanManageMatchAsync_ShouldFollowOwnerOrAdminRule_ForOfficialTournament(string userId, bool expected)
    {
        // Arrange
        var tournament = CreateTournament(isJit: false);
        var match = CreateMatch(tournament.Id, createdByUserId: null);

        // Act
        var result = await _service.CanManageMatchAsync(userId, match, tournament);

        // Assert
        result.Should().Be(expected);
    }

    /// <summary>
    /// Verifies the Quick Match matrix: the match creator and a Global Admin may modify;
    /// the sandbox tournament owner and other users may not.
    /// </summary>
    /// <param name="userId">The current user.</param>
    /// <param name="expected">The expected decision.</param>
    [Theory]
    [InlineData(CreatorId, true)]
    [InlineData(AdminId, true)]
    [InlineData(OwnerId, false)]
    [InlineData(StrangerId, false)]
    public async Task CanManageMatchAsync_ShouldFollowCreatorOrAdminRule_ForJitTournament(string userId, bool expected)
    {
        // Arrange
        var tournament = CreateTournament(isJit: true);
        var match = CreateMatch(tournament.Id, CreatorId);

        // Act
        var result = await _service.CanManageMatchAsync(userId, match, tournament);

        // Assert
        result.Should().Be(expected);
    }

    /// <summary>
    /// Verifies that a Quick Match without a recorded creator fails closed: only a Global Admin may modify it.
    /// </summary>
    /// <param name="userId">The current user.</param>
    /// <param name="expected">The expected decision.</param>
    [Theory]
    [InlineData(AdminId, true)]
    [InlineData(OwnerId, false)]
    [InlineData(StrangerId, false)]
    public async Task CanManageMatchAsync_ShouldAllowOnlyAdmin_WhenJitMatchHasNoCreator(string userId, bool expected)
    {
        // Arrange
        var tournament = CreateTournament(isJit: true);
        var match = CreateMatch(tournament.Id, createdByUserId: null);

        // Act
        var result = await _service.CanManageMatchAsync(userId, match, tournament);

        // Assert
        result.Should().Be(expected);
    }

    /// <summary>
    /// Verifies that the creator recorded on an official-tournament match grants no access (only the owner rule applies).
    /// </summary>
    [Fact]
    public async Task CanManageMatchAsync_ShouldIgnoreCreator_ForOfficialTournament()
    {
        // Arrange
        var tournament = CreateTournament(isJit: false);
        var match = CreateMatch(tournament.Id, CreatorId);

        // Act
        var result = await _service.CanManageMatchAsync(CreatorId, match, tournament);

        // Assert
        result.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that ownership of an unrelated tournament never grants access to a match (fail closed),
    /// even for a Global Admin, because the inputs are inconsistent.
    /// </summary>
    /// <param name="userId">The current user.</param>
    [Theory]
    [InlineData(OwnerId)]
    [InlineData(AdminId)]
    public async Task CanManageMatchAsync_ShouldReturnFalse_WhenMatchBelongsToAnotherTournament(string userId)
    {
        // Arrange
        var tournament = CreateTournament(isJit: false);
        var match = CreateMatch(Guid.NewGuid(), createdByUserId: null);

        // Act
        var result = await _service.CanManageMatchAsync(userId, match, tournament);

        // Assert
        result.Should().BeFalse();
    }

    #endregion

    #region EnsureCanManageTournamentAsync

    /// <summary>
    /// Verifies that the loaded tournament is returned when the user may manage it.
    /// </summary>
    [Fact]
    public async Task EnsureCanManageTournamentAsync_ShouldReturnTournament_WhenUserIsOwner()
    {
        // Arrange
        var tournament = ArrangeTournament(isJit: false);

        // Act
        var result = await _service.EnsureCanManageTournamentAsync(OwnerId, tournament.Id);

        // Assert
        result.Should().BeSameAs(tournament);
    }

    /// <summary>
    /// Verifies that a missing tournament yields a <see cref="NotFoundException"/>.
    /// </summary>
    [Fact]
    public async Task EnsureCanManageTournamentAsync_ShouldThrowNotFound_WhenTournamentDoesNotExist()
    {
        // Arrange
        var tournamentId = Guid.NewGuid();

        // Act
        var act = async () => await _service.EnsureCanManageTournamentAsync(OwnerId, tournamentId);

        // Assert
        await act.Should().ThrowAsync<NotFoundException>()
            .WithMessage($"Tournament with ID {tournamentId} was not found.");
    }

    /// <summary>
    /// Verifies that a user who may not manage the tournament gets a <see cref="ForbiddenException"/>.
    /// </summary>
    [Fact]
    public async Task EnsureCanManageTournamentAsync_ShouldThrowForbidden_WhenUserIsNotOwnerOrAdmin()
    {
        // Arrange
        var tournament = ArrangeTournament(isJit: false);

        // Act
        var act = async () => await _service.EnsureCanManageTournamentAsync(StrangerId, tournament.Id);

        // Assert
        await act.Should().ThrowAsync<ForbiddenException>()
            .WithMessage("You do not have permission to manage this tournament.");
    }

    #endregion

    #region EnsureCanManageMatchAsync

    /// <summary>
    /// Verifies that the loaded match is returned when the user created the Quick Match.
    /// </summary>
    [Fact]
    public async Task EnsureCanManageMatchAsync_ShouldReturnMatch_WhenUserIsJitCreator()
    {
        // Arrange
        var tournament = ArrangeTournament(isJit: true);
        var match = ArrangeMatch(tournament.Id, CreatorId);

        // Act
        var result = await _service.EnsureCanManageMatchAsync(CreatorId, match.Id);

        // Assert
        result.Should().BeSameAs(match);
    }

    /// <summary>
    /// Verifies that a missing match yields a <see cref="NotFoundException"/>.
    /// </summary>
    [Fact]
    public async Task EnsureCanManageMatchAsync_ShouldThrowNotFound_WhenMatchDoesNotExist()
    {
        // Arrange
        var matchId = Guid.NewGuid();

        // Act
        var act = async () => await _service.EnsureCanManageMatchAsync(OwnerId, matchId);

        // Assert
        await act.Should().ThrowAsync<NotFoundException>()
            .WithMessage($"Match with ID {matchId} was not found.");
    }

    /// <summary>
    /// Verifies that a match whose tournament cannot be loaded yields a <see cref="NotFoundException"/>.
    /// </summary>
    [Fact]
    public async Task EnsureCanManageMatchAsync_ShouldThrowNotFound_WhenTournamentDoesNotExist()
    {
        // Arrange
        var match = ArrangeMatch(Guid.NewGuid(), createdByUserId: null);

        // Act
        var act = async () => await _service.EnsureCanManageMatchAsync(OwnerId, match.Id);

        // Assert
        await act.Should().ThrowAsync<NotFoundException>()
            .WithMessage("Associated tournament not found.");
    }

    /// <summary>
    /// Verifies that another user cannot modify someone else's Quick Match.
    /// </summary>
    [Fact]
    public async Task EnsureCanManageMatchAsync_ShouldThrowForbidden_WhenUserIsNotJitCreator()
    {
        // Arrange
        var tournament = ArrangeTournament(isJit: true);
        var match = ArrangeMatch(tournament.Id, CreatorId);

        // Act
        var act = async () => await _service.EnsureCanManageMatchAsync(StrangerId, match.Id);

        // Assert
        await act.Should().ThrowAsync<ForbiddenException>()
            .WithMessage("You do not have permission to modify this match.");
    }

    #endregion

    #region Helpers

    /// <summary>
    /// Creates a tournament owned by <see cref="OwnerId"/>.
    /// </summary>
    /// <param name="isJit">Whether the tournament is the JIT Quick Match sandbox.</param>
    /// <returns>The tournament.</returns>
    private static Tournament CreateTournament(bool isJit)
        => new() { Id = Guid.NewGuid(), OwnerId = OwnerId, IsJit = isJit };

    /// <summary>
    /// Creates a match of the given tournament.
    /// </summary>
    /// <param name="tournamentId">The tournament identifier.</param>
    /// <param name="createdByUserId">The Quick Match creator, if any.</param>
    /// <returns>The match.</returns>
    private static Match CreateMatch(Guid tournamentId, string? createdByUserId)
        => new() { Id = Guid.NewGuid(), TournamentId = tournamentId, CreatedByUserId = createdByUserId };

    /// <summary>
    /// Creates a tournament and arranges the repository to return it.
    /// </summary>
    /// <param name="isJit">Whether the tournament is the JIT Quick Match sandbox.</param>
    /// <returns>The arranged tournament.</returns>
    private Tournament ArrangeTournament(bool isJit)
    {
        var tournament = CreateTournament(isJit);
        _tournamentRepositoryMock
            .Setup(r => r.GetByIdAsync(tournament.Id, It.IsAny<CancellationToken>()))
            .ReturnsAsync(tournament);
        return tournament;
    }

    /// <summary>
    /// Creates a match and arranges the repository to return it.
    /// </summary>
    /// <param name="tournamentId">The tournament identifier.</param>
    /// <param name="createdByUserId">The Quick Match creator, if any.</param>
    /// <returns>The arranged match.</returns>
    private Match ArrangeMatch(Guid tournamentId, string? createdByUserId)
    {
        var match = CreateMatch(tournamentId, createdByUserId);
        _matchRepositoryMock
            .Setup(r => r.GetByIdAsync(match.Id, It.IsAny<CancellationToken>()))
            .ReturnsAsync(match);
        return match;
    }

    #endregion
}
