using Dapper;
using FluentAssertions;
using System.Net;
using System.Net.Http.Json;
using System.Text.Json;
using TTA.BusinessLogic.Features.Users.DTOs;
using TTA.Common.Enums;
using TTA.Tests.Integration.Infrastructure;
using Xunit.Abstractions;

namespace TTA.Tests.Integration.Controllers;

/// <summary>
/// Integration tests for <c>UsersController</c> verifying that <c>GET /api/users/me</c> returns the profile of the
/// authenticated user and reports <c>isGlobalAdmin</c> only for an active Global <see cref="AppRole.FullControl"/> policy.
/// </summary>
/// <param name="fixture">The shared database fixture providing containerized PostgreSQL access.</param>
/// <param name="output">The test output helper for writing diagnostic logs during execution.</param>
public class UsersControllerTests(DatabaseFixture fixture, ITestOutputHelper output)
    : BaseApiTest(fixture, output)
{
    private const string MeUrl = "api/users/me";

    // Default claim values issued by TestAuthHandler, which UserSynchronizationMiddleware persists on the first request
    private const string DefaultEmail = "test@example.com";
    private const string DefaultDisplayName = "TestUser";

    private const int MinutesPerDay = 24 * 60;

    #region Authentication

    /// <summary>
    /// Verifies that an anonymous request returns <see cref="HttpStatusCode.Unauthorized"/> (401).
    /// </summary>
    [Fact]
    public async Task GetMe_ShouldReturnUnauthorized_WhenRequestIsAnonymous()
    {
        // Act
        var response = await ExecuteAnonymouslyAsync(() => Client.GetAsync(MeUrl));

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
    }

    #endregion

    #region Profile

    /// <summary>
    /// Verifies that a regular user without access policies receives their profile with camel-cased properties
    /// and <c>isGlobalAdmin: false</c>.
    /// </summary>
    [Fact]
    public async Task GetMe_ShouldReturnProfileWithoutGlobalAdmin_WhenUserHasNoAccessPolicies()
    {
        // Act
        var response = await Client.GetAsync(MeUrl);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);

        using var json = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
        var root = json.RootElement;
        root.GetProperty("id").GetString().Should().Be(TestUserId);
        root.GetProperty("email").GetString().Should().Be(DefaultEmail);
        root.GetProperty("displayName").GetString().Should().Be(DefaultDisplayName);
        root.GetProperty("isGlobalAdmin").GetBoolean().Should().BeFalse();
    }

    /// <summary>
    /// Verifies that the profile is read from the stored user record rather than from the identity claims.
    /// The first request synchronizes and caches the user; the stored record is then changed directly in the database.
    /// </summary>
    [Fact]
    public async Task GetMe_ShouldReturnStoredProfile_WhenStoredProfileDiffersFromClaims()
    {
        // Arrange
        (await Client.GetAsync(MeUrl)).StatusCode.Should().Be(HttpStatusCode.OK);
        await UpdateStoredProfileAsync(TestUserId, "stored@example.com", "Stored Name");

        // Act
        var response = await Client.GetAsync(MeUrl);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        (await ReadCurrentUserAsync(response))
            .Should().Be(new CurrentUserResponse(TestUserId, "stored@example.com", "Stored Name", false));
    }

    /// <summary>
    /// Verifies that the identity claims are returned with <see cref="HttpStatusCode.OK"/> (200), not 404, when the
    /// user record is deleted after the user synchronization middleware has cached the session.
    /// </summary>
    [Fact]
    public async Task GetMe_ShouldFallBackToClaims_WhenUserRecordIsDeletedAfterSynchronization()
    {
        // Arrange
        (await Client.GetAsync(MeUrl)).StatusCode.Should().Be(HttpStatusCode.OK);
        await DeleteUserAsync(TestUserId);

        // Act
        var response = await Client.GetAsync(MeUrl);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        (await ReadCurrentUserAsync(response)).Should().Be(ExpectedDefaultUser(isGlobalAdmin: false));
    }

    #endregion

    #region Global Admin

    /// <summary>
    /// Verifies that Club- and Team-scoped policies (<c>ClubAdmin</c>, <c>TeamAdmin</c>, <c>TeamEditor</c>)
    /// do not make the user a Global Admin.
    /// </summary>
    /// <param name="role">The role of the scoped policy.</param>
    /// <param name="scope">The non-Global scope of the policy.</param>
    [Theory]
    [InlineData(AppRole.FullControl, TargetScope.Club)]
    [InlineData(AppRole.FullControl, TargetScope.Team)]
    [InlineData(AppRole.Editor, TargetScope.Team)]
    public async Task GetMe_ShouldReturnNotGlobalAdmin_WhenUserHasOnlyScopedPolicy(AppRole role, TargetScope scope)
    {
        // Arrange
        await GrantAccessPolicyAsync(TestUserId, role, scope, Guid.NewGuid());

        // Act
        var response = await Client.GetAsync(MeUrl);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        (await ReadCurrentUserAsync(response)).Should().Be(ExpectedDefaultUser(isGlobalAdmin: false));
    }

    /// <summary>
    /// Verifies that a Global policy with a role lower than <see cref="AppRole.FullControl"/>
    /// does not make the user a Global Admin.
    /// </summary>
    /// <param name="role">The lower Global role.</param>
    [Theory]
    [InlineData(AppRole.Editor)]
    [InlineData(AppRole.Viewer)]
    public async Task GetMe_ShouldReturnNotGlobalAdmin_WhenGlobalPolicyHasLowerRole(AppRole role)
    {
        // Arrange
        await GrantAccessPolicyAsync(TestUserId, role, TargetScope.Global, null);

        // Act
        var response = await Client.GetAsync(MeUrl);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        (await ReadCurrentUserAsync(response)).Should().Be(ExpectedDefaultUser(isGlobalAdmin: false));
    }

    /// <summary>
    /// Verifies that an expired or revoked Global <see cref="AppRole.FullControl"/> policy
    /// does not make the user a Global Admin.
    /// </summary>
    /// <param name="expiredMinutesAgo">
    /// How many minutes ago the policy expired: <c>0</c> mirrors a revocation (<c>expiresat = now</c>),
    /// a positive value mirrors a policy that has expired in the past.
    /// </param>
    [Theory]
    [InlineData(0)]
    [InlineData(MinutesPerDay)]
    public async Task GetMe_ShouldReturnNotGlobalAdmin_WhenGlobalFullControlPolicyIsInactive(int expiredMinutesAgo)
    {
        // Arrange
        await GrantGlobalAdminAsync(TestUserId);
        await ExpireGlobalPolicyAsync(TestUserId, expiredMinutesAgo);

        // Act
        var response = await Client.GetAsync(MeUrl);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        (await ReadCurrentUserAsync(response)).Should().Be(ExpectedDefaultUser(isGlobalAdmin: false));
    }

    /// <summary>
    /// Verifies that an active Global <see cref="AppRole.FullControl"/> policy makes the user a Global Admin.
    /// </summary>
    [Fact]
    public async Task GetMe_ShouldReturnGlobalAdmin_WhenUserHasActiveGlobalFullControlPolicy()
    {
        // Arrange
        await GrantGlobalAdminAsync(TestUserId);

        // Act
        var response = await Client.GetAsync(MeUrl);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        (await ReadCurrentUserAsync(response)).Should().Be(ExpectedDefaultUser(isGlobalAdmin: true));
    }

    #endregion

    #region Helpers

    /// <summary>
    /// Builds the response expected for the default test user, whose stored profile matches the default claims.
    /// </summary>
    /// <param name="isGlobalAdmin">The expected Global Admin status.</param>
    /// <returns>The expected response.</returns>
    private static CurrentUserResponse ExpectedDefaultUser(bool isGlobalAdmin)
        => new(TestUserId, DefaultEmail, DefaultDisplayName, isGlobalAdmin);

    /// <summary>
    /// Deserializes the response body into a <see cref="CurrentUserResponse"/>.
    /// </summary>
    /// <param name="response">The HTTP response.</param>
    /// <returns>The deserialized response body.</returns>
    private static async Task<CurrentUserResponse?> ReadCurrentUserAsync(HttpResponseMessage response)
        => await response.Content.ReadFromJsonAsync<CurrentUserResponse>(JsonOptions);

    /// <summary>
    /// Overwrites the stored email and display name of the user.
    /// </summary>
    /// <param name="userId">The identifier of the user.</param>
    /// <param name="email">The new email.</param>
    /// <param name="displayName">The new display name.</param>
    /// <returns>A task representing the asynchronous operation.</returns>
    private async Task UpdateStoredProfileAsync(string userId, string email, string displayName)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(
            "UPDATE public.users SET email = @email, displayname = @displayName WHERE id = @userId",
            new { userId, email, displayName });
    }

    /// <summary>
    /// Deletes the stored user record (its access policies are removed by the cascading foreign key).
    /// </summary>
    /// <param name="userId">The identifier of the user.</param>
    /// <returns>A task representing the asynchronous operation.</returns>
    private async Task DeleteUserAsync(string userId)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync("DELETE FROM public.users WHERE id = @userId", new { userId });
    }

    /// <summary>
    /// Marks the Global policy of the user as expired. The creation time is moved into the past so that it stays
    /// before the expiration time.
    /// </summary>
    /// <param name="userId">The identifier of the user.</param>
    /// <param name="expiredMinutesAgo">How many minutes ago the policy expired.</param>
    /// <returns>A task representing the asynchronous operation.</returns>
    private async Task ExpireGlobalPolicyAsync(string userId, int expiredMinutesAgo)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(@"
            UPDATE auth.accesspolicies
            SET createdat = NOW() - INTERVAL '30 days',
                expiresat = NOW() - make_interval(mins => @expiredMinutesAgo)
            WHERE userid = @userId AND targettype = @globalScope",
            new { userId, expiredMinutesAgo, globalScope = (int)TargetScope.Global });
    }

    #endregion
}
