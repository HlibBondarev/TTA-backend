using Dapper;
using FluentAssertions;
using Npgsql;
using TTA.Tests.Integration.Infrastructure;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests for the integrity rules of the <c>public.eventdefinitionpairs</c> table: canonical order, one sport
/// per pair and cascading deletes.
/// </summary>
public class EventDefinitionPairTests(DatabaseFixture fixture) : BaseIntegrationTest(fixture)
{
    private const string CanonicalOrderConstraint = "chk_eventdefinitionpairs_canonical_order";
    private const string PairCountSql = "SELECT COUNT(*) FROM public.eventdefinitionpairs WHERE sportid = @sportId";

    private static readonly Guid LowerId = Guid.Parse("11111111-0000-0000-0288-000000000001");
    private static readonly Guid HigherId = Guid.Parse("11111111-0000-0000-0288-000000000002");
    private static readonly Guid OtherSportDefinitionId = Guid.Parse("11111111-0000-0000-0288-000000000003");

    /// <summary>
    /// Verifies that a pair is stored with all sharing rules switched off unless they are given.
    /// </summary>
    [Fact]
    public async Task Table_ShouldDefaultSharingRulesToFalse_WhenNotSpecifiedOnInsert()
    {
        // Arrange
        var (sportId, _) = await SeedTwoSportsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        await InsertPairAsync(conn, sportId, LowerId, HigherId);

        // Assert
        var rules = await conn.QuerySingleAsync<(bool Field, bool Shot, bool Proximity)>(
            "SELECT syncfieldmirrored, syncshotlocation, inferbyproximity FROM public.eventdefinitionpairs WHERE sportid = @sportId",
            new { sportId });
        rules.Should().Be((false, false, false));
    }

    /// <summary>
    /// Verifies that a reversed pair is rejected, whether or not the canonical pair is already stored.
    /// </summary>
    /// <param name="hasCanonicalPair">Whether the canonical pair is already stored.</param>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Table_ShouldRejectReversedPair(bool hasCanonicalPair)
    {
        // Arrange
        var (sportId, _) = await SeedTwoSportsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        if (hasCanonicalPair)
        {
            await InsertPairAsync(conn, sportId, LowerId, HigherId);
        }

        // Act
        Func<Task> act = async () => await InsertPairAsync(conn, sportId, HigherId, LowerId);

        // Assert
        await act.Should().ThrowAsync<PostgresException>()
            .Where(ex => ex.SqlState == PostgresErrorCodes.CheckViolation && ex.ConstraintName == CanonicalOrderConstraint);
    }

    /// <summary>
    /// Verifies that a definition cannot be paired with itself.
    /// </summary>
    [Fact]
    public async Task Table_ShouldRejectPairOfOneDefinition()
    {
        // Arrange
        var (sportId, _) = await SeedTwoSportsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        Func<Task> act = async () => await InsertPairAsync(conn, sportId, LowerId, LowerId);

        // Assert
        await act.Should().ThrowAsync<PostgresException>()
            .Where(ex => ex.SqlState == PostgresErrorCodes.CheckViolation && ex.ConstraintName == CanonicalOrderConstraint);
    }

    /// <summary>
    /// Verifies that definitions of different sports cannot be paired under either of their sports.
    /// </summary>
    /// <param name="useFirstSport">Whether the pair is stored under the sport of its first definition.</param>
    /// <param name="constraint">The foreign key that must be violated.</param>
    [Theory]
    [InlineData(true, "fk_eventdefinitionpairs_second")]
    [InlineData(false, "fk_eventdefinitionpairs_first")]
    public async Task Table_ShouldRejectCrossSportPair(bool useFirstSport, string constraint)
    {
        // Arrange
        var (sportId, otherSportId) = await SeedTwoSportsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        Func<Task> act = async () => await InsertPairAsync(
            conn, useFirstSport ? sportId : otherSportId, LowerId, OtherSportDefinitionId);

        // Assert
        await act.Should().ThrowAsync<PostgresException>()
            .Where(ex => ex.SqlState == PostgresErrorCodes.ForeignKeyViolation && ex.ConstraintName == constraint);
    }

    /// <summary>
    /// Verifies that hard-deleting either definition of a pair deletes the pair.
    /// </summary>
    /// <param name="deleteFirst">Whether the first definition is deleted.</param>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task Table_ShouldDeletePair_WhenOneDefinitionIsDeleted(bool deleteFirst)
    {
        // Arrange
        var (sportId, _) = await SeedTwoSportsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await InsertPairAsync(conn, sportId, LowerId, HigherId);

        // Act
        await conn.ExecuteAsync(
            "DELETE FROM public.eventdefinitions WHERE id = @id", new { id = deleteFirst ? LowerId : HigherId });

        // Assert
        (await conn.ExecuteScalarAsync<int>(PairCountSql, new { sportId })).Should().Be(0);
    }

    /// <summary>
    /// Verifies that deleting a sport deletes its definitions together with their pairs.
    /// </summary>
    [Fact]
    public async Task Table_ShouldDeletePair_WhenSportIsDeleted()
    {
        // Arrange
        var (sportId, _) = await SeedTwoSportsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await InsertPairAsync(conn, sportId, LowerId, HigherId);

        // Act
        await conn.ExecuteAsync("DELETE FROM public.sports WHERE id = @sportId", new { sportId });

        // Assert
        (await conn.ExecuteScalarAsync<int>(PairCountSql, new { sportId })).Should().Be(0);
    }

    private static Task<int> InsertPairAsync(System.Data.IDbConnection conn, Guid sportId, Guid firstId, Guid secondId) =>
        conn.ExecuteAsync(@"
            INSERT INTO public.eventdefinitionpairs (sportid, firsteventdefinitionid, secondeventdefinitionid)
            VALUES (@sportId, @firstId, @secondId)",
            new { sportId, firstId, secondId });

    /// <summary>
    /// Creates a sport with two event definitions and another sport with one event definition.
    /// </summary>
    /// <returns>The identifiers of both sports.</returns>
    private async Task<(Guid SportId, Guid OtherSportId)> SeedTwoSportsAsync()
    {
        var sportId = Guid.NewGuid();
        var otherSportId = Guid.NewGuid();

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        conn.Open();
        using var transaction = conn.BeginTransaction();
        foreach (var id in new[] { sportId, otherSportId })
        {
            await conn.ExecuteAsync(@"
                INSERT INTO public.sports (id, name, shortname, defaultconfigid) VALUES (@id, @name, 'PRS', @configId);
                INSERT INTO public.sportconfigurations
                    (id, sportid, usescleantime, periodscount, perioddurationminutes, fieldsize, rosterlimit, lineuplimit,
                     activeplayerslimit, playground, fieldlength, fieldwidth)
                VALUES (@configId, @id, false, 2, 45, '105x68', 25, 11, 11, 'Playground', 105, 68);",
                new { id, name = $"Pair Sport {id:N}", configId = Guid.NewGuid() }, transaction);
        }

        await conn.ExecuteAsync(@"
            INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, createdat) VALUES
            (@LowerId, @sportId, 'Steal', 'ST', true, NOW()),
            (@HigherId, @sportId, 'Turnover', 'TO', false, NOW()),
            (@OtherSportDefinitionId, @otherSportId, 'Turnover', 'TO', false, NOW());",
            new { LowerId, HigherId, OtherSportDefinitionId, sportId, otherSportId }, transaction);
        transaction.Commit();

        return (sportId, otherSportId);
    }
}
