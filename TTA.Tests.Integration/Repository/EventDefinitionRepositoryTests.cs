using Dapper;
using FluentAssertions;
using System.Data.Common;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;
using TTA.Tests.Integration.Infrastructure;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests for the <see cref="EventDefinitionRepository" />.
/// Validates data access logic and PostgreSQL storage function integration for event definitions, user presets, and soft-delete operations.
/// </summary>
public class EventDefinitionRepositoryTests : BaseIntegrationTest
{
    private readonly EventDefinitionRepository _repository;

    /// <summary>
    /// Initializes a new instance of the <see cref="EventDefinitionRepositoryTests" /> class.
    /// </summary>
    /// <param name="fixture">The shared database fixture.</param>
    public EventDefinitionRepositoryTests(DatabaseFixture fixture) : base(fixture)
    {
        _repository = new EventDefinitionRepository(fixture.ConnectionFactory);
    }

    #region GetMatchEventDefinitionsAsync Tests

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.GetMatchEventDefinitionsAsync" /> returns 
    /// system default event definitions when no user-specific preset is configured.
    /// </summary>
    [Fact]
    public async Task GetMatchEventDefinitionsAsync_ShouldReturnDefaultEventDefinitions_WhenMatchAndSystemDefinitionsExist()
    {
        // Arrange
        var (matchId, sportId, _, definitionIds) = await SeedFullEnvironmentAsync(createSystemDefs: true);

        // Act
        var definitions = await _repository.GetMatchEventDefinitionsAsync(matchId);

        // Assert
        var result = definitions.ToList();
        result.Should().NotBeNull();
        result.Should().HaveCount(definitionIds.Count);
        result.Should().OnlyContain(d => d.SportId == sportId && !d.IsCustom && d.IsEnabled);
        result.Select(d => d.Id).Should().BeEquivalentTo(definitionIds);
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.GetMatchEventDefinitionsAsync" /> returns 
    /// active user preset definitions when a valid user identifier is provided.
    /// </summary>
    [Fact]
    public async Task GetMatchEventDefinitionsAsync_ShouldReturnUserPresetDefinitions_WhenUserPresetExists()
    {
        // Arrange
        var (matchId, sportId, userId, definitionIds) = await SeedFullEnvironmentAsync(createSystemDefs: true);

        // Create active user preset for def1 only
        using (var conn = Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.ExecuteAsync(@"
                INSERT INTO public.usereventpresets (userid, eventdefinitionid, sortorder, createdat) 
                VALUES (@userId, @defId, 0, NOW())",
                new { userId, defId = definitionIds[0] });
        }

        // Act
        var definitions = await _repository.GetMatchEventDefinitionsAsync(matchId, userId);

        // Assert
        var result = definitions.ToList();
        result.Should().NotBeNull();
        result.Should().HaveCount(1);
        result[0].Id.Should().Be(definitionIds[0]);
        result[0].IsEnabled.Should().BeTrue();
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.GetMatchEventDefinitionsAsync" /> returns 
    /// an empty collection when no event definitions exist for the match's sport.
    /// </summary>
    [Fact]
    public async Task GetMatchEventDefinitionsAsync_ShouldReturnEmpty_WhenNoDefinitionsExistForSport()
    {
        // Arrange
        var (matchId, _, _, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        // Act
        var definitions = await _repository.GetMatchEventDefinitionsAsync(matchId);

        // Assert
        definitions.Should().NotBeNull();
        definitions.Should().BeEmpty();
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.GetMatchEventDefinitionsAsync" /> throws a 
    /// <see cref="Npgsql.PostgresException" /> when the specified match does not exist in the database.
    /// </summary>
    [Fact]
    public async Task GetMatchEventDefinitionsAsync_ShouldThrowPostgresException_WhenMatchDoesNotExist()
    {
        // Arrange
        var nonExistentMatchId = Guid.NewGuid();

        // Act
        Func<Task> act = async () => await _repository.GetMatchEventDefinitionsAsync(nonExistentMatchId);

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .WithMessage($"*Match with ID {nonExistentMatchId} not found.*");
    }

    /// <summary>
    /// Verifies that GetMatchEventDefinitionsAsync filters out custom definitions 
    /// owned by other users during match hydration, even if linked in user presets.
    /// </summary>
    [Fact]
    public async Task GetMatchEventDefinitionsAsync_ShouldExcludeCustomDefinitionsOfOtherUsers()
    {
        // Arrange
        var (matchId, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: true);
        var otherUserId = $"auth0|other-user-{Guid.NewGuid():N}";
        var foreignDefId = Guid.NewGuid();

        using (var conn = Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.ExecuteAsync(@"
                INSERT INTO public.users (id, email, displayname, createdat) 
                VALUES (@userId, 'other@tta.com', 'Other User', NOW());

                INSERT INTO public.eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, isshot, createdat)
                VALUES (@defId, @sportId, @userId, 'Foreign Action', 'FRG', true, false, NOW());

                INSERT INTO public.usereventpresets (userid, eventdefinitionid, sortorder, createdat)
                VALUES (@currentUserId, @defId, 0, NOW());",
                new { userId = otherUserId, defId = foreignDefId, sportId, currentUserId = userId });
        }

        // Act
        var definitions = await _repository.GetMatchEventDefinitionsAsync(matchId, userId);

        // Assert
        definitions.Should().NotContain(d => d.Id == foreignDefId);
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.GetMatchEventDefinitionsAsync" /> orders 
    /// system default definitions by positivity (positive first) and default position rank ASC when no user preset exists.
    /// </summary>
    [Fact]
    public async Task GetMatchEventDefinitionsAsync_ShouldOrderByPositivityAndDefaultPosition_WhenNoUserPresetExists()
    {
        // Arrange
        var (matchId, sportId, _, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var posDef1 = Guid.NewGuid();
        var posDef2 = Guid.NewGuid();
        var negDef1 = Guid.NewGuid();
        var negDef2 = Guid.NewGuid();

        using (var conn = Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.ExecuteAsync(@"
                INSERT INTO public.eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, isshot, defaultposition, createdat)
                VALUES 
                (@posDef2, @sportId, NULL, 'Goal', 'G', true, true, 2, NOW()),
                (@posDef1, @sportId, NULL, 'Steal', 'ST', true, false, 1, NOW()),
                (@negDef2, @sportId, NULL, 'Exclusion', 'E', false, false, 2, NOW()),
                (@negDef1, @sportId, NULL, 'Turnover', 'TO', false, false, 1, NOW())",
                new { posDef1, posDef2, negDef1, negDef2, sportId });
        }

        // Act
        var definitions = (await _repository.GetMatchEventDefinitionsAsync(matchId)).ToList();

        // Assert
        definitions.Should().HaveCount(4);

        // Positive actions first, ordered by defaultposition ASC (1, then 2)
        definitions[0].Id.Should().Be(posDef1);
        definitions[0].IsPositive.Should().BeTrue();
        definitions[0].IsShot.Should().BeFalse();
        definitions[0].SortOrder.Should().Be(1);

        definitions[1].Id.Should().Be(posDef2);
        definitions[1].IsPositive.Should().BeTrue();
        definitions[1].IsShot.Should().BeTrue();
        definitions[1].SortOrder.Should().Be(2);

        // Negative actions second, ordered by defaultposition ASC (1, then 2)
        definitions[2].Id.Should().Be(negDef1);
        definitions[2].IsPositive.Should().BeFalse();
        definitions[2].IsShot.Should().BeFalse();
        definitions[2].SortOrder.Should().Be(1);

        definitions[3].Id.Should().Be(negDef2);
        definitions[3].IsPositive.Should().BeFalse();
        definitions[3].IsShot.Should().BeFalse();
        definitions[3].SortOrder.Should().Be(2);
    }

    #endregion

    #region UpsertCustomAsync Tests

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync" /> successfully creates 
    /// a new custom event definition entity without mutating active user presets.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldInsertNewCustomEventDefinition_WithoutMutatingPresets()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var customDefinition = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Custom Tactical Block",
            ShortName = "C-BLK",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        var created = await _repository.UpsertCustomAsync(customDefinition);

        // Assert
        created.Should().NotBeNull();
        created!.Id.Should().Be(customDefinition.Id);
        created.Name.Should().Be("Custom Tactical Block");
        created.OwnerId.Should().Be(userId);
        created.IsShot.Should().BeFalse();

        // Verify database state: no user preset entry should exist automatically
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var presetCount = await conn.ExecuteScalarAsync<int>(
            "SELECT COUNT(*) FROM public.usereventpresets WHERE userid = @userId AND eventdefinitionid = @defId",
            new { userId, defId = customDefinition.Id });

        presetCount.Should().Be(0);
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync" /> correctly persists the <c>IsShot</c> flag
    /// when creating a custom event definition.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldPersistIsShotFlag_WhenCustomDefinitionCreated()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var shotDefinition = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Custom Penalty Shot",
            ShortName = "C-PEN",
            IsPositive = true,
            IsShot = true,
            Score = 2,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        var created = await _repository.UpsertCustomAsync(shotDefinition);

        // Assert
        created.Should().NotBeNull();
        created!.Id.Should().Be(shotDefinition.Id);
        created.IsShot.Should().BeTrue("IsShot flag must be persisted as true in the database");
        created.Score.Should().Be(2, "Score must be persisted in the database");

        // Verify database state directly
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var dbRow = await conn.QuerySingleAsync<(bool IsShot, int Score)>(
            "SELECT isshot AS IsShot, score AS Score FROM public.eventdefinitions WHERE id = @id",
            new { id = shotDefinition.Id });

        dbRow.IsShot.Should().BeTrue();
        dbRow.Score.Should().Be(2);
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync"/> throws PostgresException (P0001)
    /// when attempting to create a custom event definition with a negative score.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenScoreIsNegative()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var invalidDefinition = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Negative Score Event",
            ShortName = "NEG",
            IsPositive = true,
            IsShot = false,
            Score = -1,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(invalidDefinition);

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .Where(ex => ex.SqlState == "P0001" && ex.MessageText.Contains("Score must be non-negative."));
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync"/> is idempotent when re-posting 
    /// an existing custom event definition with identical attributes.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldBeIdempotent_WhenRePostingExistingCustomEventDefinition()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var customDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Tactical Move",
            ShortName = "MOVE",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        await _repository.UpsertCustomAsync(customDef);

        var rePostedDef = new EventDefinition
        {
            Id = customDef.Id, // Same ID
            SportId = sportId,
            OwnerId = userId,
            Name = "Tactical Move", // Identical attributes for idempotency
            ShortName = "MOVE",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        var result = await _repository.UpsertCustomAsync(rePostedDef);

        // Assert
        result.Should().NotBeNull();
        result!.Name.Should().Be("Tactical Move");
        result.ShortName.Should().Be("MOVE");
        result.IsPositive.Should().BeTrue();
        result.IsShot.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync" /> throws PostgresException (P0001)
    /// when attempting to reuse an event definition identifier whose existing record has IsSoftDeleted set to true.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenReusingSoftDeletedDefinitionId()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var customDefId = Guid.NewGuid();
        var entity = new EventDefinition
        {
            Id = customDefId,
            SportId = sportId,
            OwnerId = userId,
            Name = "Original Custom Action",
            ShortName = "OCA",
            IsPositive = true,
            IsShot = false,
            IsSoftDeleted = false,
            CreatedAt = DateTime.UtcNow
        };

        await _repository.UpsertCustomAsync(entity);
        await _repository.SoftDeleteAsync(customDefId, userId);

        var reusedEntity = new EventDefinition
        {
            Id = customDefId, // Attempting to reuse soft-deleted ID
            SportId = sportId,
            OwnerId = userId,
            Name = "Attempt Reused Action",
            ShortName = "ARA",
            IsPositive = false,
            IsShot = false,
            IsSoftDeleted = false,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(reusedEntity);

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .WithMessage("*Cannot update or reuse a soft-deleted event definition*");
    }

    /// <summary>
    /// Verifies that sequential insertions of custom event definitions for the same user and sport
    /// successfully insert multiple definitions without mutating presets.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldSuccessfullyInsertMultipleCustomDefinitions()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var firstDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "First Tactical Block",
            ShortName = "BLK1",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        var secondDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Second Tactical Block",
            ShortName = "BLK2",
            IsPositive = true,
            IsShot = true,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        var firstResult = await _repository.UpsertCustomAsync(firstDef);
        var secondResult = await _repository.UpsertCustomAsync(secondDef);

        // Assert
        firstResult.Should().NotBeNull();
        secondResult.Should().NotBeNull();
        firstResult!.Id.Should().Be(firstDef.Id);
        firstResult.IsShot.Should().BeFalse();
        secondResult!.Id.Should().Be(secondDef.Id);
        secondResult.IsShot.Should().BeTrue();
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync"/> throws PostgresException (P0001)
    /// when a user attempts to upsert a custom event definition owned by another user.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenUserIsNotOwner()
    {
        // Arrange
        var (_, sportId, ownerUserId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var otherUserId = "other-user-" + Guid.NewGuid().ToString("N")[..8];

        using (var conn = Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.ExecuteAsync(
                "INSERT INTO public.users (id, email, displayname, createdat) VALUES (@id, 'other@example.com', 'Other User', NOW())",
                new { id = otherUserId });
        }

        var customDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = ownerUserId,
            Name = "Original Action",
            ShortName = "OA",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        await _repository.UpsertCustomAsync(customDef);

        // Act: Attempt to modify the same definition ID using a different owner ID
        var unauthorizedDef = new EventDefinition
        {
            Id = customDef.Id,
            SportId = sportId,
            OwnerId = otherUserId,
            Name = "Original Action",
            ShortName = "OA",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        Func<Task> act = async () => await _repository.UpsertCustomAsync(unauthorizedDef);

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .Where(ex => ex.SqlState == "P0001" && ex.MessageText.Contains("Access denied"));
    }

    #endregion

    #region SoftDeleteAsync Tests

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.SoftDeleteAsync" /> sets <c>issoftdeleted = TRUE</c> 
    /// for a user-owned custom definition and removes it from active presets.
    /// </summary>
    [Fact]
    public async Task SoftDeleteAsync_ShouldSoftDeleteCustomEventDefinition_AndRemoveFromPresets()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var customDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Definition To Delete",
            ShortName = "DEL",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        await _repository.UpsertCustomAsync(customDef);

        // Seed a preset row so the assertion verifies active removal during soft-delete
        using (var connection = Fixture.ConnectionFactory.CreateConnection())
        {
            await connection.ExecuteAsync(@"
                INSERT INTO public.usereventpresets (userid, eventdefinitionid, sortorder, createdat) 
                VALUES (@userId, @definitionId, 0, NOW())",
                new { userId, definitionId = customDef.Id });
        }

        // Act
        var deleted = await _repository.SoftDeleteAsync(customDef.Id, userId);

        // Assert
        deleted.Should().BeTrue();

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var isSoftDeleted = await conn.ExecuteScalarAsync<bool>(
            "SELECT issoftdeleted FROM public.eventdefinitions WHERE id = @id",
            new { id = customDef.Id });

        isSoftDeleted.Should().BeTrue();

        var presetCount = await conn.ExecuteScalarAsync<int>(
            "SELECT COUNT(*) FROM public.usereventpresets WHERE eventdefinitionid = @id",
            new { id = customDef.Id });

        presetCount.Should().Be(0);
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.SoftDeleteAsync" /> returns false when 
    /// trying to delete a non-existent definition or one not owned by the specified user.
    /// </summary>
    [Fact]
    public async Task SoftDeleteAsync_ShouldReturnFalse_WhenDefinitionNotFoundOrNotOwnedByUser()
    {
        // Arrange
        var (_, _, userId, definitionIds) = await SeedFullEnvironmentAsync(createSystemDefs: true);

        // System default definitions (ownerid IS NULL) cannot be soft-deleted by user
        // Act
        var result = await _repository.SoftDeleteAsync(definitionIds[0], userId);

        // Assert
        result.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.SoftDeleteAsync"/> returns false when 
    /// attempting to soft-delete an event definition that has already been soft-deleted.
    /// </summary>
    [Fact]
    public async Task SoftDeleteAsync_ShouldReturnFalse_WhenAlreadySoftDeleted()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var customDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Already Deleted Action",
            ShortName = "ADA",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        await _repository.UpsertCustomAsync(customDef);

        // First call soft-deletes the record and returns true
        var firstDeleteResult = await _repository.SoftDeleteAsync(customDef.Id, userId);
        firstDeleteResult.Should().BeTrue();

        // Act: Attempt to soft-delete the same definition a second time
        var secondDeleteResult = await _repository.SoftDeleteAsync(customDef.Id, userId);

        // Assert: Second attempt must return false as row is no longer active
        secondDeleteResult.Should().BeFalse();
    }

    #endregion

    #region GetAvailableForUserAsync Tests

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.GetAvailableForUserAsync" /> returns system default
    /// and user custom event definitions enriched with layout ordering and preset enablement metadata.
    /// </summary>
    [Fact]
    public async Task GetAvailableForUserAsync_ShouldReturnSystemAndCustomDefinitions_EnrichedWithPresetState()
    {
        // Arrange
        var (_, sportId, userId, systemDefIds) = await SeedFullEnvironmentAsync(createSystemDefs: true);

        var customDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Custom Tactical Move",
            ShortName = "CTM",
            IsPositive = true,
            IsShot = true,
            CreatedAt = DateTime.UtcNow
        };

        await _repository.UpsertCustomAsync(customDef);

        // Act
        var available = await _repository.GetAvailableForUserAsync(userId, sportId);

        // Assert
        var list = available.ToList();
        list.Should().NotBeNull();
        list.Should().HaveCount(systemDefIds.Count + 1);

        var customItem = list.FirstOrDefault(x => x.Id == customDef.Id);
        customItem.Should().NotBeNull();
        customItem!.IsCustom.Should().BeTrue();
        customItem.IsShot.Should().BeTrue();
        customItem.IsEnabled.Should().BeFalse(); // Not automatically enabled in presets on creation

        var systemItem = list.FirstOrDefault(x => x.Id == systemDefIds[0]);
        systemItem.Should().NotBeNull();
        systemItem!.IsCustom.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.GetAvailableForUserAsync" /> respects the ordering contract:
    /// Enabled definitions ordered by sort order ASC, followed by disabled/unconfigured definitions ordered by name ASC.
    /// </summary>
    [Fact]
    public async Task GetAvailableForUserAsync_ShouldObeyOrderingContract_WithPresetsAndUnconfiguredDefinitions()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var defA = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Alpha Action",
            ShortName = "ACT_A",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        var defB = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Beta Action",
            ShortName = "ACT_B",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        var defC = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Charlie Action",
            ShortName = "ACT_C",
            IsPositive = true,
            IsShot = true,
            CreatedAt = DateTime.UtcNow
        };

        var defD = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Delta Action",
            ShortName = "ACT_D",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        await _repository.UpsertCustomAsync(defA);
        await _repository.UpsertCustomAsync(defB);
        await _repository.UpsertCustomAsync(defC);
        await _repository.UpsertCustomAsync(defD);

        // Add presets for defC (sortorder = 10) and defB (sortorder = 5), leaving defA and defD unconfigured
        using (var conn = Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.ExecuteAsync(@"
                INSERT INTO public.usereventpresets (userid, eventdefinitionid, sortorder, createdat) 
                VALUES 
                (@userId, @defCId, 10, NOW()),
                (@userId, @defBId, 5, NOW())",
                new { userId, defCId = defC.Id, defBId = defB.Id });
        }

        // Act
        var available = await _repository.GetAvailableForUserAsync(userId, sportId);

        // Assert
        var result = available.ToList();
        result.Should().HaveCount(4);

        // Expected sequence: Enabled first ordered by sortorder ASC (defB with 5, then defC with 10),
        // followed by unconfigured items ordered by name ASC (defA "Alpha Action", then defD "Delta Action")
        result.Select(x => x.Id).Should().ContainInConsecutiveOrder(defB.Id, defC.Id, defA.Id, defD.Id);

        result[0].Id.Should().Be(defB.Id);
        result[0].IsEnabled.Should().BeTrue();
        result[0].SortOrder.Should().Be(5);

        result[1].Id.Should().Be(defC.Id);
        result[1].IsEnabled.Should().BeTrue();
        result[1].IsShot.Should().BeTrue();
        result[1].SortOrder.Should().Be(10);

        result[2].Id.Should().Be(defA.Id);
        result[2].IsEnabled.Should().BeFalse();

        result[3].Id.Should().Be(defD.Id);
        result[3].IsEnabled.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.GetAvailableForUserAsync" /> populates 
    /// <c>SortOrder</c> using <c>DefaultPosition</c> when no user preset is configured for the definition.
    /// </summary>
    [Fact]
    public async Task GetAvailableForUserAsync_ShouldFallbackSortOrderToDefaultPosition_WhenNoPresetConfigured()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var def1 = Guid.NewGuid();
        var def2 = Guid.NewGuid();

        using (var conn = Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.ExecuteAsync(@"
                INSERT INTO public.eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, isshot, defaultposition, createdat)
                VALUES 
                (@def1, @sportId, NULL, 'Steal', 'ST', true, false, 1, NOW()),
                (@def2, @sportId, NULL, 'Key Pass', 'SP', true, false, 2, NOW())",
                new { def1, def2, sportId });
        }

        // Act
        var available = (await _repository.GetAvailableForUserAsync(userId, sportId)).ToList();

        // Assert
        available.Should().HaveCount(2);

        var item1 = available.First(x => x.Id == def1);
        item1.SortOrder.Should().Be(1);
        item1.IsEnabled.Should().BeFalse();

        var item2 = available.First(x => x.Id == def2);
        item2.SortOrder.Should().Be(2);
        item2.IsEnabled.Should().BeFalse();
    }

    #endregion

    #region Concurrency & Advisory Lock Tests

    /// <summary>
    /// Verifies that concurrent calls to <see cref="EventDefinitionRepository.UpsertCustomAsync"/> for the same user and sport 
    /// are properly serialized via PostgreSQL advisory locks without deadlocks or errors.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ConcurrentCallsSameUserAndSport_ShouldSerializeWithoutConflicts()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var firstDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Concurrent Action A",
            ShortName = "ACT_A",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        var secondDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Concurrent Action B",
            ShortName = "ACT_B",
            IsPositive = false,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        var startGate = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);

        // Act
        var task1 = Task.Run(async () =>
        {
            await startGate.Task;
            return await _repository.UpsertCustomAsync(firstDef);
        });

        var task2 = Task.Run(async () =>
        {
            await startGate.Task;
            return await _repository.UpsertCustomAsync(secondDef);
        });

        startGate.SetResult(true);

        Func<Task> act = async () => await Task.WhenAll(task1, task2);

        // Assert
        await act.Should().NotThrowAsync();

        var created1 = await task1;
        var created2 = await task2;

        created1.Should().NotBeNull();
        created2.Should().NotBeNull();
    }

    /// <summary>
    /// Verifies that concurrent calls to <see cref="EventDefinitionRepository.UpsertCustomAsync"/> and 
    /// <see cref="EventDefinitionRepository.SoftDeleteAsync"/> for the same user/sport execute safely in parallel without conflicts.
    /// </summary>
    [Fact]
    public async Task UpsertAndSoftDelete_ConcurrentOperations_ShouldSerializeWithAdvisoryLockWithoutErrors()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var existingDefId = Guid.NewGuid();
        var initialDef = new EventDefinition
        {
            Id = existingDefId,
            SportId = sportId,
            OwnerId = userId,
            Name = "Definition To Delete Concurrently",
            ShortName = "DEL_C",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        await _repository.UpsertCustomAsync(initialDef);

        var newDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "New Definition Inserted Concurrently",
            ShortName = "INS_C",
            IsPositive = false,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        var startGate = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);

        // Act
        var deleteTask = Task.Run(async () =>
        {
            await startGate.Task;
            return await _repository.SoftDeleteAsync(existingDefId, userId);
        });

        var upsertTask = Task.Run(async () =>
        {
            await startGate.Task;
            return await _repository.UpsertCustomAsync(newDef);
        });

        startGate.SetResult(true);

        Func<Task> act = async () => await Task.WhenAll(deleteTask, upsertTask);

        // Assert
        await act.Should().NotThrowAsync();

        var deleteResult = await deleteTask;
        var upsertResult = await upsertTask;

        deleteResult.Should().BeTrue();
        upsertResult.Should().NotBeNull();

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var isSoftDeleted = await conn.ExecuteScalarAsync<bool>(
            "SELECT issoftdeleted FROM public.eventdefinitions WHERE id = @id",
            new { id = existingDefId });

        isSoftDeleted.Should().BeTrue();
    }

    /// <summary>
    /// Verifies that advisory locks scoped to different users/sports do not block each other,
    /// allowing full parallelism across distinct user sessions.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_DifferentUsers_ShouldNotBlockEachOther()
    {
        // Arrange
        var (_, sportId, user1, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var user2 = $"auth0|user-two-{Guid.NewGuid():N}";

        using (var conn = Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.ExecuteAsync(
                "INSERT INTO public.users (id, email, displayname, createdat) VALUES (@id, 'user2@tta.com', 'User Two', NOW())",
                new { id = user2 });
        }

        var defUser1 = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = user1,
            Name = "User 1 Action",
            ShortName = "U1A",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        var defUser2 = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = user2,
            Name = "User 2 Action",
            ShortName = "U2A",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        var task1 = Task.Run(() => _repository.UpsertCustomAsync(defUser1));
        var task2 = Task.Run(() => _repository.UpsertCustomAsync(defUser2));

        Func<Task> act = async () => await Task.WhenAll(task1, task2);

        // Assert
        await act.Should().NotThrowAsync();

        var created1 = await task1;
        var created2 = await task2;

        created1.Should().NotBeNull();
        created2.Should().NotBeNull();
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync" /> throws PostgresException (P0001)
    /// when attempting to create a custom event definition with a duplicate active name and same IsPositive flag for the same user and sport.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenDuplicateActiveNameAndPositivityExistsForUserAndSport()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var existingDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Duplicate Action Name",
            ShortName = "ACT1",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        await _repository.UpsertCustomAsync(existingDef);

        var duplicateDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Duplicate Action Name", // Identical active name
            ShortName = "ACT2",
            IsPositive = true, // Identical IsPositive flag -> should fail
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(duplicateDef);

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .WithMessage("*An active custom event definition with this name and positivity already exists for the sport.*");
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync" /> successfully creates a custom event 
    /// definition sharing an identical name with an existing active definition for the same user/sport when IsPositive differs.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldSucceed_WhenDuplicateNameHasDifferentIsPositive()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var positiveDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Foul",
            ShortName = "FOL-P",
            IsPositive = true, // Positive Foul
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        var negativeDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Foul", // Same name
            ShortName = "FOL-N",
            IsPositive = false, // Opposite IsPositive -> allowed
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        var createdPositive = await _repository.UpsertCustomAsync(positiveDef);
        var createdNegative = await _repository.UpsertCustomAsync(negativeDef);

        // Assert
        createdPositive.Should().NotBeNull();
        createdNegative.Should().NotBeNull();
        createdPositive!.Name.Should().Be("Foul");
        createdNegative!.Name.Should().Be("Foul");
        createdPositive.IsPositive.Should().BeTrue();
        createdNegative.IsPositive.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync"/> throws PostgresException (P0001)
    /// when attempting to modify semantic fields (name, shortname, ispositive, isshot) of an existing active custom definition.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenModifyingExistingDefinitionAttributes()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var existingDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Initial Name",
            ShortName = "INIT",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        await _repository.UpsertCustomAsync(existingDef);

        var modifiedDef = new EventDefinition
        {
            Id = existingDef.Id, // Same ID
            SportId = sportId,
            OwnerId = userId,
            Name = "Modified Name", // Attempting to change attribute
            ShortName = "INIT",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(modifiedDef);

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .WithMessage("*Modifying existing custom event definition attributes is prohibited.*");
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync"/> throws PostgresException (P0001)
    /// when attempting to modify the immutable SportId attribute of an existing custom definition.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenModifyingSportId()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);

        var existingDef = new EventDefinition
        {
            Id = Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = "Tactical Pass",
            ShortName = "PASS",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        await _repository.UpsertCustomAsync(existingDef);

        var modifiedDef = new EventDefinition
        {
            Id = existingDef.Id, // Same ID
            SportId = Guid.NewGuid(), // Attempting to change immutable SportId
            OwnerId = userId,
            Name = "Tactical Pass",
            ShortName = "PASS",
            IsPositive = true,
            IsShot = false,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(modifiedDef);

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .WithMessage("*Modifying existing custom event definition attributes is prohibited.*");
    }

    #endregion

    #region FoulImpact & Penalty Duration Tests

    private static EventDefinition BuildFoulDefinition(
        Guid sportId, string userId, FoulImpact foulImpact, int? penaltyDurationSeconds, Guid? id = null, string name = "Custom Red Card")
    {
        return new EventDefinition
        {
            Id = id ?? Guid.NewGuid(),
            SportId = sportId,
            OwnerId = userId,
            Name = name,
            ShortName = "CRC",
            IsPositive = false,
            IsShot = false,
            FoulImpact = foulImpact,
            PenaltyDurationSeconds = penaltyDurationSeconds,
            CreatedAt = DateTime.UtcNow
        };
    }

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync"/> persists and returns
    /// <c>FoulImpact</c> and <c>PenaltyDurationSeconds</c>.
    /// </summary>
    [Theory]
    [InlineData(FoulImpact.None, null)]
    [InlineData(FoulImpact.PersonalFoul, 18)]
    [InlineData(FoulImpact.DisqualificationWithSub, 18)]
    [InlineData(FoulImpact.DisqualificationNoSub, 300)]
    [InlineData(FoulImpact.DisqualificationNoSub, null)]
    public async Task UpsertCustomAsync_ShouldPersistFoulImpactAndPenaltyDuration(FoulImpact foulImpact, int? penaltySeconds)
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var definition = BuildFoulDefinition(sportId, userId, foulImpact, penaltySeconds);

        // Act
        var created = await _repository.UpsertCustomAsync(definition);

        // Assert
        created.Should().NotBeNull();
        created!.FoulImpact.Should().Be(foulImpact);
        created.PenaltyDurationSeconds.Should().Be(penaltySeconds);

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var stored = await conn.QuerySingleAsync<(int FoulImpact, int? Penalty)>(
            "SELECT foulimpact AS FoulImpact, penaltydurationseconds AS Penalty FROM public.eventdefinitions WHERE id = @id",
            new { id = definition.Id });
        stored.FoulImpact.Should().Be((int)foulImpact);
        stored.Penalty.Should().Be(penaltySeconds);
    }

    /// <summary>
    /// Verifies that calling <c>public.upsert_custom_event_definition</c> directly with only its original
    /// eight arguments defaults <c>foulimpact</c> to <c>0</c> (<see cref="FoulImpact.None"/>),
    /// <c>penaltydurationseconds</c> to <c>NULL</c> and <c>isteamevent</c> to <c>FALSE</c>.
    /// </summary>
    [Fact]
    public async Task UpsertCustomEventDefinition_ShouldDefaultFoulColumns_WhenCalledWithOriginalEightArguments()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var id = Guid.NewGuid();
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var created = await conn.QuerySingleAsync<EventDefinition>(@"
            SELECT * FROM public.upsert_custom_event_definition(
                @p_id,
                @p_sport_id,
                @p_owner_id,
                @p_name,
                @p_short_name,
                @p_is_positive,
                @p_is_shot,
                @p_score
            )",
            new
            {
                p_id = id,
                p_sport_id = sportId,
                p_owner_id = userId,
                p_name = "Plain Action",
                p_short_name = "PA",
                p_is_positive = true,
                p_is_shot = false,
                p_score = 0
            });

        // Assert
        created.FoulImpact.Should().Be(FoulImpact.None);
        created.PenaltyDurationSeconds.Should().BeNull();
        created.IsTeamEvent.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that the stored function rejects an out-of-range foul impact with a business rule error (P0001).
    /// </summary>
    [Theory]
    [InlineData(-1)]
    [InlineData(4)]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenFoulImpactIsOutOfRange(int rawValue)
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var definition = BuildFoulDefinition(sportId, userId, (FoulImpact)rawValue, null);

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(definition);

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .Where(ex => ex.SqlState == "P0001")
            .WithMessage("*Foul impact must be between 0 and 3.*");
    }

    /// <summary>
    /// Verifies that the stored function rejects a zero or negative penalty duration with a business rule error (P0001).
    /// </summary>
    [Theory]
    [InlineData(0)]
    [InlineData(-5)]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenPenaltyDurationIsNotPositive(int seconds)
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var definition = BuildFoulDefinition(sportId, userId, FoulImpact.DisqualificationWithSub, seconds);

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(definition);

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .Where(ex => ex.SqlState == "P0001")
            .WithMessage("*Penalty duration must be greater than zero.*");
    }

    /// <summary>
    /// Verifies that re-posting an existing custom definition with identical foul attributes is idempotent.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldBeIdempotent_WhenRePostingSameFoulAttributes()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var id = Guid.NewGuid();
        await _repository.UpsertCustomAsync(BuildFoulDefinition(sportId, userId, FoulImpact.PersonalFoul, 18, id));

        // Act
        var result = await _repository.UpsertCustomAsync(BuildFoulDefinition(sportId, userId, FoulImpact.PersonalFoul, 18, id));

        // Assert
        result!.FoulImpact.Should().Be(FoulImpact.PersonalFoul);
        result.PenaltyDurationSeconds.Should().Be(18);
    }

    /// <summary>
    /// Verifies that <c>FoulImpact</c> is an immutable attribute of an existing custom definition.
    /// </summary>
    [Fact]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenChangingFoulImpactOfExistingDefinition()
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var id = Guid.NewGuid();
        await _repository.UpsertCustomAsync(BuildFoulDefinition(sportId, userId, FoulImpact.PersonalFoul, 18, id));

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(
            BuildFoulDefinition(sportId, userId, FoulImpact.DisqualificationNoSub, 18, id));

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .WithMessage("*Modifying existing custom event definition attributes is prohibited.*");
    }

    /// <summary>
    /// Verifies that <c>PenaltyDurationSeconds</c> is an immutable attribute of an existing custom definition,
    /// including changes from a value to <c>NULL</c>.
    /// </summary>
    [Theory]
    [InlineData(300)]
    [InlineData(null)]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenChangingPenaltyDurationOfExistingDefinition(int? newSeconds)
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var id = Guid.NewGuid();
        await _repository.UpsertCustomAsync(BuildFoulDefinition(sportId, userId, FoulImpact.DisqualificationWithSub, 18, id));

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(
            BuildFoulDefinition(sportId, userId, FoulImpact.DisqualificationWithSub, newSeconds, id));

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .WithMessage("*Modifying existing custom event definition attributes is prohibited.*");
    }

    /// <summary>
    /// Verifies that the table CHECK constraints reject invalid <c>foulimpact</c> and <c>penaltydurationseconds</c> values.
    /// </summary>
    [Theory]
    [InlineData(4, null)]
    [InlineData(-1, null)]
    [InlineData(0, 0)]
    [InlineData(1, -18)]
    public async Task Table_ShouldRejectInvalidFoulColumns_WithCheckViolation(int foulImpact, int? penaltySeconds)
    {
        // Arrange
        var (_, sportId, _, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        Func<Task> act = async () => await conn.ExecuteAsync(@"
            INSERT INTO public.eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, foulimpact, penaltydurationseconds, createdat)
            VALUES (@id, @sportId, NULL, 'Invalid Foul', 'IF', false, @foulImpact, @penalty, NOW())",
            new { id = Guid.NewGuid(), sportId, foulImpact, penalty = penaltySeconds });

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>().Where(ex => ex.SqlState == "23514");
    }

    /// <summary>
    /// Verifies that system definitions inserted without the new columns default to <c>foulimpact = 0</c> and a NULL duration.
    /// </summary>
    [Fact]
    public async Task Table_ShouldDefaultFoulColumns_WhenNotSpecifiedOnInsert()
    {
        // Arrange
        var (_, _, _, definitionIds) = await SeedFullEnvironmentAsync(createSystemDefs: true);
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var rows = (await conn.QueryAsync<(int FoulImpact, int? Penalty)>(
            "SELECT foulimpact AS FoulImpact, penaltydurationseconds AS Penalty FROM public.eventdefinitions WHERE id = ANY(@ids)",
            new { ids = definitionIds.ToArray() })).ToList();

        // Assert
        rows.Should().HaveCount(definitionIds.Count);
        rows.Should().OnlyContain(r => r.FoulImpact == 0 && r.Penalty == null);
    }

    /// <summary>
    /// Verifies that match hydration (default system branch) returns <c>FoulImpact</c> and <c>PenaltyDurationSeconds</c>.
    /// </summary>
    [Fact]
    public async Task GetMatchEventDefinitionsAsync_ShouldReturnFoulAttributes_ForSystemDefinitions()
    {
        // Arrange
        var (matchId, sportId, _, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var redCardId = Guid.NewGuid();
        using (var conn = Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.ExecuteAsync(@"
                INSERT INTO public.eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, foulimpact, penaltydurationseconds, createdat)
                VALUES (@id, @sportId, NULL, 'Red Card (No Substitution)', 'RCN', false, 3, 300, NOW())",
                new { id = redCardId, sportId });
        }

        // Act
        var result = (await _repository.GetMatchEventDefinitionsAsync(matchId)).ToList();

        // Assert
        var projection = result.Should().ContainSingle(d => d.Id == redCardId).Subject;
        projection.FoulImpact.Should().Be(FoulImpact.DisqualificationNoSub);
        projection.PenaltyDurationSeconds.Should().Be(300);
    }

    /// <summary>
    /// Verifies that match hydration (user preset branch) and the available-definitions query return
    /// <c>FoulImpact</c> and <c>PenaltyDurationSeconds</c> for custom definitions.
    /// </summary>
    [Fact]
    public async Task GetMatchEventDefinitionsAndAvailableForUser_ShouldReturnFoulAttributes_ForCustomDefinitions()
    {
        // Arrange
        var (matchId, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var definition = BuildFoulDefinition(sportId, userId, FoulImpact.DisqualificationWithSub, 18);
        await _repository.UpsertCustomAsync(definition);

        using (var conn = Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.ExecuteAsync(@"
                INSERT INTO public.usereventpresets (userid, eventdefinitionid, sortorder, createdat)
                VALUES (@userId, @defId, 0, NOW())",
                new { userId, defId = definition.Id });
        }

        // Act
        var matchDefinitions = (await _repository.GetMatchEventDefinitionsAsync(matchId, userId)).ToList();
        var availableDefinitions = (await _repository.GetAvailableForUserAsync(userId, sportId)).ToList();

        // Assert
        var fromMatch = matchDefinitions.Should().ContainSingle(d => d.Id == definition.Id).Subject;
        fromMatch.FoulImpact.Should().Be(FoulImpact.DisqualificationWithSub);
        fromMatch.PenaltyDurationSeconds.Should().Be(18);

        var fromAvailable = availableDefinitions.Should().ContainSingle(d => d.Id == definition.Id).Subject;
        fromAvailable.FoulImpact.Should().Be(FoulImpact.DisqualificationWithSub);
        fromAvailable.PenaltyDurationSeconds.Should().Be(18);
    }

    #endregion

    #region Team Event Tests

    private static EventDefinition BuildTeamEventDefinition(Guid sportId, string userId, bool isTeamEvent, Guid? id = null) => new()
    {
        Id = id ?? Guid.NewGuid(),
        SportId = sportId,
        OwnerId = userId,
        Name = "Coach Challenge",
        ShortName = "CCH",
        IsPositive = true,
        IsTeamEvent = isTeamEvent,
        CreatedAt = DateTime.UtcNow
    };

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync"/> persists and returns <c>IsTeamEvent</c>,
    /// and that re-posting the same definition is idempotent.
    /// </summary>
    /// <param name="isTeamEvent">The team event flag of the custom definition.</param>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task UpsertCustomAsync_ShouldPersistIsTeamEvent(bool isTeamEvent)
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var definition = BuildTeamEventDefinition(sportId, userId, isTeamEvent);

        // Act
        var created = await _repository.UpsertCustomAsync(definition);
        var rePosted = await _repository.UpsertCustomAsync(definition);

        // Assert
        created!.IsTeamEvent.Should().Be(isTeamEvent);
        rePosted!.IsTeamEvent.Should().Be(isTeamEvent);

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var stored = await conn.QuerySingleAsync<bool>(
            "SELECT isteamevent FROM public.eventdefinitions WHERE id = @id", new { id = definition.Id });
        stored.Should().Be(isTeamEvent);
    }

    /// <summary>
    /// Verifies that <c>IsTeamEvent</c> is an immutable attribute of an existing custom definition in both directions.
    /// </summary>
    /// <param name="initialValue">The team event flag the definition was created with.</param>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenFlippingIsTeamEventOfExistingDefinition(bool initialValue)
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var id = Guid.NewGuid();
        await _repository.UpsertCustomAsync(BuildTeamEventDefinition(sportId, userId, initialValue, id));

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(
            BuildTeamEventDefinition(sportId, userId, !initialValue, id));

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .Where(ex => ex.SqlState == "P0001")
            .WithMessage("*Modifying existing custom event definition attributes is prohibited.*");
    }

    /// <summary>
    /// Verifies that <c>IsTeamEvent</c> is projected by the available-definitions query and by both match hydration
    /// branches (system defaults and user preset).
    /// </summary>
    [Fact]
    public async Task GetMatchEventDefinitionsAndAvailableForUser_ShouldProjectIsTeamEvent()
    {
        // Arrange
        var (matchId, sportId, userId, playerDefinitionIds) = await SeedFullEnvironmentAsync(createSystemDefs: true);
        var timeoutId = Guid.NewGuid();
        var customTeamEvent = BuildTeamEventDefinition(sportId, userId, isTeamEvent: true);
        await _repository.UpsertCustomAsync(customTeamEvent);

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(@"
            INSERT INTO public.eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, isteamevent, createdat)
            VALUES (@timeoutId, @sportId, NULL, 'Timeout', 'TA', true, true, NOW())",
            new { timeoutId, sportId });

        // Act
        var available = await _repository.GetAvailableForUserAsync(userId, sportId);
        var systemDefaults = await _repository.GetMatchEventDefinitionsAsync(matchId);

        await conn.ExecuteAsync(@"
            INSERT INTO public.usereventpresets (userid, eventdefinitionid, sortorder, createdat)
            VALUES (@userId, @teamEventId, 0, NOW()), (@userId, @playerEventId, 1, NOW())",
            new { userId, teamEventId = customTeamEvent.Id, playerEventId = playerDefinitionIds[0] });
        var preset = await _repository.GetMatchEventDefinitionsAsync(matchId, userId);

        // Assert
        available.Where(d => d.IsTeamEvent).Select(d => d.Id).Should().BeEquivalentTo([timeoutId, customTeamEvent.Id]);
        available.Where(d => !d.IsTeamEvent).Select(d => d.Id).Should().BeEquivalentTo(playerDefinitionIds);
        systemDefaults.Where(d => d.IsTeamEvent).Select(d => d.Id).Should().Equal(timeoutId);
        systemDefaults.Where(d => !d.IsTeamEvent).Select(d => d.Id).Should().BeEquivalentTo(playerDefinitionIds);
        preset.Select(d => (d.Id, d.IsTeamEvent)).Should().Equal((customTeamEvent.Id, true), (playerDefinitionIds[0], false));
    }

    #endregion

    #region Possession Change & Own Goal Tests

    private static EventDefinition BuildPossessionDefinition(
        Guid sportId, string userId, PossessionChange possessionChange, bool isOwnGoal, Guid? id = null) => new()
    {
        Id = id ?? Guid.NewGuid(),
        SportId = sportId,
        OwnerId = userId,
        Name = "Custom Own Goal",
        ShortName = "COG",
        IsPositive = false,
        Score = 1,
        PossessionChange = possessionChange,
        IsOwnGoal = isOwnGoal,
        CreatedAt = DateTime.UtcNow
    };

    /// <summary>
    /// Verifies that <see cref="EventDefinitionRepository.UpsertCustomAsync"/> persists and returns the possession change
    /// and the own goal flag, and that re-posting the same definition is idempotent.
    /// </summary>
    /// <param name="possessionChange">The possession change of the custom definition.</param>
    /// <param name="isOwnGoal">The own goal flag of the custom definition.</param>
    [Theory]
    [InlineData(PossessionChange.None, false)]
    [InlineData(PossessionChange.Gained, false)]
    [InlineData(PossessionChange.Lost, true)]
    public async Task UpsertCustomAsync_ShouldPersistPossessionChangeAndIsOwnGoal(PossessionChange possessionChange, bool isOwnGoal)
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var definition = BuildPossessionDefinition(sportId, userId, possessionChange, isOwnGoal);

        // Act
        var created = await _repository.UpsertCustomAsync(definition);
        var rePosted = await _repository.UpsertCustomAsync(definition);

        // Assert
        (created!.PossessionChange, created.IsOwnGoal).Should().Be((possessionChange, isOwnGoal));
        (rePosted!.PossessionChange, rePosted.IsOwnGoal).Should().Be((possessionChange, isOwnGoal));
    }

    /// <summary>
    /// Verifies that the possession change and the own goal flag are immutable attributes of an existing custom definition.
    /// </summary>
    /// <param name="newChange">The possession change of the second request.</param>
    /// <param name="newIsOwnGoal">The own goal flag of the second request.</param>
    [Theory]
    [InlineData(PossessionChange.Gained, true)]
    [InlineData(PossessionChange.Lost, false)]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenChangingPossessionChangeOrIsOwnGoal(
        PossessionChange newChange, bool newIsOwnGoal)
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var id = Guid.NewGuid();
        await _repository.UpsertCustomAsync(BuildPossessionDefinition(sportId, userId, PossessionChange.Lost, isOwnGoal: true, id));

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(
            BuildPossessionDefinition(sportId, userId, newChange, newIsOwnGoal, id));

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .Where(ex => ex.SqlState == "P0001")
            .WithMessage("*Modifying existing custom event definition attributes is prohibited.*");
    }

    /// <summary>
    /// Verifies that the storage function rejects an undefined possession change with SQLSTATE P0001.
    /// </summary>
    /// <param name="rawValue">The undefined enum value.</param>
    [Theory]
    [InlineData(-1)]
    [InlineData(3)]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenPossessionChangeIsOutOfRange(int rawValue)
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var definition = BuildPossessionDefinition(sportId, userId, (PossessionChange)rawValue, isOwnGoal: false);

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(definition);

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .Where(ex => ex.SqlState == "P0001")
            .WithMessage("*Possession change must be between 0 and 2.*");
    }

    /// <summary>
    /// Verifies that the storage function rejects an own goal that is positive or has no score with SQLSTATE P0001.
    /// </summary>
    /// <param name="isPositive">Whether the event is positive.</param>
    /// <param name="score">The score of the event.</param>
    [Theory]
    [InlineData(true, 1)]
    [InlineData(false, 0)]
    public async Task UpsertCustomAsync_ShouldThrowException_WhenOwnGoalIsPositiveOrUnscored(bool isPositive, int score)
    {
        // Arrange
        var (_, sportId, userId, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        var definition = BuildPossessionDefinition(sportId, userId, PossessionChange.None, isOwnGoal: true);
        definition.IsPositive = isPositive;
        definition.Score = score;

        // Act
        Func<Task> act = async () => await _repository.UpsertCustomAsync(definition);

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .Where(ex => ex.SqlState == "P0001")
            .WithMessage("*An own goal must be a negative event with a score greater than zero.*");
    }

    /// <summary>
    /// Verifies that the table itself rejects an invalid possession change and an invalid own goal with a check violation.
    /// </summary>
    /// <param name="possessionChange">The raw possession change value.</param>
    /// <param name="isOwnGoal">Whether the event is an own goal.</param>
    /// <param name="isPositive">Whether the event is positive.</param>
    /// <param name="score">The score of the event.</param>
    /// <param name="constraint">The constraint that must be violated.</param>
    [Theory]
    [InlineData(-1, false, false, 0, "chk_eventdefinitions_possessionchange")]
    [InlineData(3, false, false, 0, "chk_eventdefinitions_possessionchange")]
    [InlineData(0, true, true, 1, "chk_eventdefinitions_owngoal_negative_score")]
    [InlineData(0, true, false, 0, "chk_eventdefinitions_owngoal_negative_score")]
    public async Task Table_ShouldRejectInvalidPossessionChangeAndOwnGoal_WithCheckViolation(
        int possessionChange, bool isOwnGoal, bool isPositive, int score, string constraint)
    {
        // Arrange
        var (_, sportId, _, _) = await SeedFullEnvironmentAsync(createSystemDefs: false);
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        Func<Task> act = async () => await conn.ExecuteAsync(@"
            INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, score, possessionchange, isowngoal, createdat)
            VALUES (@id, @sportId, 'Invalid Event', 'INV', @isPositive, @score, @possessionChange, @isOwnGoal, NOW())",
            new { id = Guid.NewGuid(), sportId, isPositive, score, possessionChange, isOwnGoal });

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .Where(ex => ex.SqlState == Npgsql.PostgresErrorCodes.CheckViolation && ex.ConstraintName == constraint);
    }

    /// <summary>
    /// Verifies that the possession change and the own goal flag are projected by the available-definitions query and by
    /// both match hydration branches, and that definitions created without them stay neutral.
    /// </summary>
    [Fact]
    public async Task GetMatchEventDefinitionsAndAvailableForUser_ShouldProjectPossessionChangeAndIsOwnGoal()
    {
        // Arrange
        var (matchId, sportId, userId, neutralIds) = await SeedFullEnvironmentAsync(createSystemDefs: true);
        var custom = BuildPossessionDefinition(sportId, userId, PossessionChange.Lost, isOwnGoal: true);
        await _repository.UpsertCustomAsync(custom);
        var stealId = Guid.NewGuid();

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(@"
            INSERT INTO public.eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, possessionchange, createdat)
            VALUES (@stealId, @sportId, NULL, 'Steal', 'ST', true, 1, NOW())",
            new { stealId, sportId });

        // Act
        var available = await _repository.GetAvailableForUserAsync(userId, sportId);
        var systemDefaults = await _repository.GetMatchEventDefinitionsAsync(matchId);
        await conn.ExecuteAsync(
            "INSERT INTO public.usereventpresets (userid, eventdefinitionid, sortorder, createdat) VALUES (@userId, @customId, 0, NOW())",
            new { userId, customId = custom.Id });
        var preset = await _repository.GetMatchEventDefinitionsAsync(matchId, userId);

        // Assert
        var neutral = neutralIds.Select(id => (id, PossessionChange.None, false)).ToList();
        available.Select(d => (d.Id, d.PossessionChange, d.IsOwnGoal)).Should().BeEquivalentTo(
            [.. neutral, (stealId, PossessionChange.Gained, false), (custom.Id, PossessionChange.Lost, true)]);
        systemDefaults.Select(d => (d.Id, d.PossessionChange, d.IsOwnGoal)).Should().BeEquivalentTo(
            [.. neutral, (stealId, PossessionChange.Gained, false)]);
        preset.Select(d => (d.Id, d.PossessionChange, d.IsOwnGoal)).Should().Equal((custom.Id, PossessionChange.Lost, true));
    }

    #endregion

    #region Seed Helpers

    private async Task<(Guid MatchId, Guid SportId, string UserId, List<Guid> DefinitionIds)> SeedFullEnvironmentAsync(bool createSystemDefs)
    {
        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        await using var transaction = await conn.BeginTransactionAsync();

        // 1. Geography Setup
        await conn.ExecuteAsync(@"
            INSERT INTO public.countries (name, code) 
            SELECT 'Ukraine', 'UA' WHERE NOT EXISTS (SELECT 1 FROM public.countries WHERE name = 'Ukraine')",
            transaction: transaction);

        var countryId = await conn.QuerySingleAsync<int>(
            "SELECT id FROM public.countries WHERE name = 'Ukraine'",
            transaction: transaction);

        await conn.ExecuteAsync(@"
            INSERT INTO public.regions (countryid, name) 
            SELECT @cid, 'Dnipro Region' WHERE NOT EXISTS (SELECT 1 FROM public.regions WHERE name = 'Dnipro Region' AND countryid = @cid)",
            new { cid = countryId },
            transaction: transaction);

        var regionId = await conn.QuerySingleAsync<int>(
            "SELECT id FROM public.regions WHERE name = 'Dnipro Region'",
            transaction: transaction);

        var cityId = Guid.Parse("11111111-1111-1111-1111-111111111111");
        await conn.ExecuteAsync(@"
            INSERT INTO public.cities (id, regionid, name) 
            SELECT @id, @rid, 'Dnipro' WHERE NOT EXISTS (SELECT 1 FROM public.cities WHERE id = @id)",
            new { id = cityId, rid = regionId },
            transaction: transaction);

        // 2. User Setup
        var userId = "auth0|integration-tester";
        await conn.ExecuteAsync(@"
            INSERT INTO public.users (id, email, displayname, createdat) 
            SELECT @id, 'test@tta.com', 'Tester', NOW() WHERE NOT EXISTS (SELECT 1 FROM public.users WHERE id = @id)",
            new { id = userId },
            transaction: transaction);

        // 3. Sport & SportConfiguration Setup
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        var shortName = $"S_{sportId:N}"[..10];

        await conn.ExecuteAsync(@"
            INSERT INTO public.sports (id, name, shortname, defaultconfigid) 
            VALUES (@id, @name, @shortname, @configId)",
            new { id = sportId, name = $"Sport_{sportId:N}", shortname = shortName, configId },
            transaction: transaction);

        await conn.ExecuteAsync(@"
            INSERT INTO public.sportconfigurations (id, sportid, usescleantime, periodscount, perioddurationminutes, fieldsize, rosterlimit, lineuplimit, activeplayerslimit, playground, fieldlength, fieldwidth) 
            VALUES (@id, @sid, false, 2, 45, '105x68', 25, 11, 7, 'Playground', 25, 20)",
            new { id = configId, sid = sportId },
            transaction: transaction);

        // 4. Event Definitions Setup
        var definitionIds = new List<Guid>();

        if (createSystemDefs)
        {
            var def1 = Guid.NewGuid();
            var def2 = Guid.NewGuid();

            await conn.ExecuteAsync(@"
                INSERT INTO public.eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, isshot, createdat)
                VALUES 
                (@id1, @sid, NULL, 'Goal', 'G', true, true, NOW()),
                (@id2, @sid, NULL, 'Foul', 'F', false, false, NOW())",
                new { id1 = def1, id2 = def2, sid = sportId },
                transaction: transaction);

            definitionIds.Add(def1);
            definitionIds.Add(def2);
        }

        // 5. Transactional Entities Setup (Club, Tournament, Team, Match)
        var suffix = Guid.NewGuid().ToString("N")[..6];

        var clubId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.clubs (id, cityid, name, createdat) VALUES (@id, @cityid, @name, NOW())",
            new { id = clubId, cityid = cityId, name = $"Club_{suffix}" },
            transaction: transaction);

        var tournamentId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.tournaments (id, sportid, configurationid, cityid, ownerid, name, startdate, createdat) 
            VALUES (@id, @sid, @configId, @cityid, @oid, @name, NOW(), NOW())",
            new { id = tournamentId, sid = sportId, configId, cityid = cityId, oid = userId, name = $"Tournament_{suffix}" },
            transaction: transaction);

        var teamId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.teams (id, clubid, sportid, name, gender, createdat) VALUES (@id, @cid, @sid, @name, 0, NOW())",
            new { id = teamId, cid = clubId, sid = sportId, name = $"Team_{suffix}" },
            transaction: transaction);

        var matchId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.matches (id, tournamentid, hometeamid, guestteamid, scheduledat, createdat) 
            VALUES (@id, @tid, @teamid, @teamid, NOW(), NOW())",
            new { id = matchId, tid = tournamentId, teamid = teamId },
            transaction: transaction);

        await transaction.CommitAsync();

        return (matchId, sportId, userId, definitionIds);
    }

    #endregion
}