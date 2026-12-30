using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;

namespace TTA.DataAccess.Tests.Repository;

/// <summary>
/// Unit tests for <see cref="EventDefinitionRepository"/>: executed statement, parameters and cancellation token propagation.
/// </summary>
public class EventDefinitionRepositoryTests : RecordingRepositoryTestBase
{
    /// <summary>
    /// Verifies that the possession change is sent as an integer together with the own goal flag.
    /// </summary>
    /// <param name="possessionChange">The possession change of the custom definition.</param>
    /// <param name="isOwnGoal">The own goal flag of the custom definition.</param>
    [Theory]
    [InlineData(PossessionChange.None, false)]
    [InlineData(PossessionChange.Gained, false)]
    [InlineData(PossessionChange.Lost, true)]
    public async Task UpsertCustomAsync_ShouldSendPossessionChangeAndOwnGoal(PossessionChange possessionChange, bool isOwnGoal)
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        var repository = new EventDefinitionRepository(Factory);
        var definition = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = Guid.NewGuid(),
            OwnerId = "auth0|user123",
            Name = "Custom Action",
            ShortName = "CA",
            Score = 1,
            PossessionChange = possessionChange,
            IsOwnGoal = isOwnGoal
        };

        // Act
        await repository.UpsertCustomAsync(definition, cts.Token);

        // Assert
        var command = Assert.Single(Connection.Commands);
        Assert.Equal(SqlStatements.ForEventDefinitions.UpsertCustomEventDefinition, command.Sql);
        Assert.Contains($"@{SqlParameters.PossessionChange}, @{SqlParameters.IsOwnGoal}", command.Sql);
        Assert.Equal((int)possessionChange, command.Parameters[SqlParameters.PossessionChange]);
        Assert.Equal(isOwnGoal, command.Parameters[SqlParameters.IsOwnGoal]);
        Assert.Equal(cts.Token, command.CancellationToken);
    }
}
