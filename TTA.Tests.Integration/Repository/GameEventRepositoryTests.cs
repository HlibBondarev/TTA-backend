using Dapper;
using FluentAssertions;
using Npgsql;
using System.Data.Common;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;
using TTA.Tests.Integration.Infrastructure;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests for the <see cref="GameEventRepository"/>.
/// Validates data access logic and PostgreSQL storage function integration for batch operations.
/// </summary>
public class GameEventRepositoryTests : BaseIntegrationTest
{
    private readonly GameEventRepository _repository;

    /// <summary>
    /// Initializes a new instance of the <see cref="GameEventRepositoryTests"/> class.
    /// </summary>
    /// <param name="fixture">The shared database fixture instance.</param>
    public GameEventRepositoryTests(DatabaseFixture fixture) : base(fixture)
    {
        _repository = new GameEventRepository(fixture.ConnectionFactory);
    }

    #region Integration Tests

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.UpsertAsync"/> correctly persists a batch of new game events.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldPersistNewEvent_WhenDataIsValid()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var gameEvent = CreateEventModel(context.LineupId, context.DefinitionId);

        // Act
        var result = await _repository.UpsertAsync(context.MatchId, [gameEvent]);

        // Assert
        result.Should().NotBeNull();
        var savedEvent = result.Should().ContainSingle().Subject;
        savedEvent.Id.Should().Be(gameEvent.Id);

        var persisted = await _repository.GetByIdAsync(gameEvent.Id);
        persisted.Should().NotBeNull();
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.GetByIdAsync"/> retrieves an existing game event.
    /// </summary>
    [Fact]
    public async Task GetByIdAsync_ShouldReturnEntity_WhenExists()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var gameEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        await _repository.UpsertAsync(context.MatchId, [gameEvent]);

        // Act
        var result = await _repository.GetByIdAsync(gameEvent.Id);

        // Assert
        result.Should().NotBeNull();
        result!.Id.Should().Be(gameEvent.Id);
    }

    /// <summary>
    /// Verifies that detailed game event data is returned correctly when the event exists.
    /// </summary>
    [Fact]
    public async Task GetByIdWithDetailsAsync_ShouldReturnDetailedData_WhenExists()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var newEvent = CreateEventModel(context.LineupId, context.DefinitionId);

        // Act
        await _repository.UpsertAsync(context.MatchId, [newEvent]);
        var result = await _repository.GetByIdWithDetailsAsync(newEvent.Id);

        // Assert
        Assert.Equal(newEvent.Id, result!.Id);
        result.Score.Should().Be(1);
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.GetMatchEventsAsync"/> returns all events for a match timeline.
    /// </summary>
    [Fact]
    public async Task GetMatchEventsAsync_ShouldReturnTimeline_ForSpecificMatch()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var event1 = CreateEventModel(context.LineupId, context.DefinitionId);
        var event2 = CreateEventModel(context.LineupId, context.DefinitionId);

        await _repository.UpsertAsync(context.MatchId, [event1, event2]);

        // Act
        var timeline = await _repository.GetMatchEventsAsync(context.MatchId);

        // Assert
        var events = timeline.ToList();
        events.Count.Should().BeGreaterThanOrEqualTo(2);
        events.Should().OnlyContain(e => e.Score == 1);
    }

    /// <summary>
    /// Verifies that an event is successfully removed from the database.
    /// </summary>
    [Fact]
    public async Task DeleteAsync_ShouldRemoveEvent_WhenExists()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var newEvent = CreateEventModel(context.LineupId, context.DefinitionId);

        // Ensure record exists before deletion
        await _repository.UpsertAsync(context.MatchId, [newEvent]);

        // Act
        var isDeleted = await _repository.DeleteAsync(newEvent.Id);
        var deletedCheck = await _repository.GetByIdAsync(newEvent.Id);

        // Assert
        isDeleted.Should().BeTrue("Repository must return true when the record is successfully deleted");
        deletedCheck.Should().BeNull("The record should no longer exist in the database");
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.NormalizeMatchEventsTimeAsync"/> successfully invokes 
    /// the database storage function to batch update event timestamps using piecewise-linear scale coefficients.
    /// </summary>
    [Fact]
    public async Task NormalizeMatchEventsTimeAsync_ShouldBatchUpdateNormalizedMatchTime_BasedOnTimeAnchors()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();

        var now = DateTime.UtcNow;
        var baseTime = new DateTime(now.Year, now.Month, now.Day, now.Hour, now.Minute, now.Second, DateTimeKind.Utc);

        var configId = Guid.Empty;
        var originalDuration = 0;

        using (var conn = Fixture.ConnectionFactory.CreateConnection())
        {
            var configData = await conn.QuerySingleAsync<(Guid Id, int Duration)>(@"
                SELECT id, perioddurationminutes 
                FROM public.sportconfigurations 
                WHERE id = (SELECT configurationid FROM public.tournaments WHERE id = (SELECT tournamentid FROM public.matches WHERE id = @mid));",
                new { mid = context.MatchId });

            configId = configData.Id;
            originalDuration = configData.Duration;

            await conn.ExecuteAsync(@"
                UPDATE public.sportconfigurations 
                SET perioddurationminutes = 8 
                WHERE id = @id;",
                new { id = configId });

            await conn.ExecuteAsync("DELETE FROM public.timeanchors WHERE matchid = @mid;", new { mid = context.MatchId });

            await conn.ExecuteAsync(@"
                INSERT INTO public.timeanchors (id, matchid, teamid, periodnumber, type, timestamp)
                SELECT v.id, @mid, m.hometeamid, 1, v.type, v.ts
                FROM public.matches m
                CROSS JOIN (VALUES (@id1, 0, @t0), (@id2, 1, @t10)) AS v(id, type, ts)
                WHERE m.id = @mid;",
                new
                {
                    id1 = Guid.NewGuid(),
                    id2 = Guid.NewGuid(),
                    mid = context.MatchId,
                    t0 = baseTime,
                    t10 = baseTime.AddSeconds(600)
                });
        }

        try
        {
            var gameEvent = CreateEventModel(context.LineupId, context.DefinitionId);
            gameEvent.PeriodNumber = 1;
            gameEvent.EventTimestamp = baseTime.AddSeconds(300);
            gameEvent.NormalizedMatchTime = TimeSpan.Zero;

            await _repository.UpsertAsync(context.MatchId, [gameEvent]);

            Guid teamId;
            using (var conn = Fixture.ConnectionFactory.CreateConnection())
            {
                teamId = await conn.QuerySingleAsync<Guid>(@"
                    SELECT pr.teamid 
                    FROM public.matchlineups ml
                    JOIN public.playerrosters pr ON ml.playerrosterid = pr.id
                    WHERE ml.id = @lid;", new { lid = context.LineupId });
            }

            // Act
            await _repository.NormalizeMatchEventsTimeAsync(context.MatchId, teamId);

            // Assert
            var updatedEvent = await _repository.GetByIdAsync(gameEvent.Id);
            updatedEvent.Should().NotBeNull();

            var expectedNormalizedTime = TimeSpan.FromSeconds(240);
            updatedEvent!.NormalizedMatchTime.Should().NotBeNull();
            updatedEvent.NormalizedMatchTime!.Value.Should().BeCloseTo(expectedNormalizedTime, TimeSpan.FromMilliseconds(500));
        }
        finally
        {
            if (configId != Guid.Empty)
            {
                using (var conn = Fixture.ConnectionFactory.CreateConnection())
                {
                    await conn.ExecuteAsync(@"
                        UPDATE public.sportconfigurations 
                        SET perioddurationminutes = @Minutes 
                        WHERE id = @Id;",
                        new { Minutes = originalDuration, Id = configId });
                }
            }
        }
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.NormalizeMatchEventsTimeAsync"/> uses only the target team's anchors:
    /// the home team (14:00 timeline, no stoppages) and the guest team (16:00 timeline, 4-minute stoppage) of the same
    /// match produce exact, independent normalized match times.
    /// </summary>
    [Fact]
    public async Task NormalizeMatchEventsTimeAsync_ShouldNormalizeEachTeamIndependently_WhenBothTeamsHaveAnchors()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var guest = await SeedGuestTeamLineupAsync(context.MatchId);
        var homeTeamId = await GetHomeTeamIdAsync(context.MatchId);
        await SetNominalPeriodMinutesAsync(context.MatchId, 8);

        var homeStart = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);
        var guestStart = new DateTime(2026, 8, 8, 16, 0, 0, DateTimeKind.Utc);

        // Home: 10 active minutes -> K = 8 / 10 = 0.8
        await InsertAnchorsAsync(context.MatchId, homeTeamId,
            (TimeAnchorType.PeriodStart, homeStart),
            (TimeAnchorType.PeriodEnd, homeStart.AddMinutes(10)));

        // Guest: 3 + 5 = 8 active minutes (4-minute stoppage) -> K = 8 / 8 = 1.0
        await InsertAnchorsAsync(context.MatchId, guest.TeamId,
            (TimeAnchorType.PeriodStart, guestStart),
            (TimeAnchorType.StoppageStart, guestStart.AddMinutes(3)),
            (TimeAnchorType.StoppageEnd, guestStart.AddMinutes(7)),
            (TimeAnchorType.PeriodEnd, guestStart.AddMinutes(12)));

        var homeEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        homeEvent.EventTimestamp = homeStart.AddMinutes(5);
        var guestEvent = CreateEventModel(guest.LineupId, context.DefinitionId);
        guestEvent.EventTimestamp = guestStart.AddMinutes(9);
        await _repository.UpsertAsync(context.MatchId, [homeEvent, guestEvent]);

        // Act
        await _repository.NormalizeMatchEventsTimeAsync(context.MatchId, homeTeamId);
        await _repository.NormalizeMatchEventsTimeAsync(context.MatchId, guest.TeamId);

        // Assert
        // Home: 300 s active * 0.8 = 240 s
        (await _repository.GetByIdAsync(homeEvent.Id))!.NormalizedMatchTime!.Value
            .Should().BeCloseTo(TimeSpan.FromSeconds(240), TimeSpan.FromMilliseconds(500));

        // Guest: (180 s + 120 s) active * 1.0 = 300 s
        (await _repository.GetByIdAsync(guestEvent.Id))!.NormalizedMatchTime!.Value
            .Should().BeCloseTo(TimeSpan.FromSeconds(300), TimeSpan.FromMilliseconds(500));
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.NormalizeMatchEventsTimeAsync"/> validates both ends of a segment
    /// (parity with <c>TimeNormalizationService</c>): for PeriodStart (0m) -> StoppageEnd (2m) -> StoppageStart (6m) ->
    /// PeriodEnd (10m) only StoppageEnd -> StoppageStart (4 active minutes) counts, so K = 8 / 4 = 2.0.
    /// An event at 4m gets 120 s * 2 = 240 s; an event at 8m (outside any active segment) gets 240 s * 2 = 480 s.
    /// </summary>
    [Fact]
    public async Task NormalizeMatchEventsTimeAsync_ShouldIgnoreSegment_WhenClosingAnchorIsNotAnEndType()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var homeTeamId = await GetHomeTeamIdAsync(context.MatchId);
        await SetNominalPeriodMinutesAsync(context.MatchId, 8);
        var start = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);

        await InsertAnchorsAsync(context.MatchId, homeTeamId,
            (TimeAnchorType.PeriodStart, start),
            (TimeAnchorType.StoppageEnd, start.AddMinutes(2)),
            (TimeAnchorType.StoppageStart, start.AddMinutes(6)),
            (TimeAnchorType.PeriodEnd, start.AddMinutes(10)));

        var activeEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        activeEvent.EventTimestamp = start.AddMinutes(4);
        var stoppageEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        stoppageEvent.EventTimestamp = start.AddMinutes(8);
        await _repository.UpsertAsync(context.MatchId, [activeEvent, stoppageEvent]);

        // Act
        await _repository.NormalizeMatchEventsTimeAsync(context.MatchId, homeTeamId);

        // Assert
        (await _repository.GetByIdAsync(activeEvent.Id))!.NormalizedMatchTime!.Value
            .Should().BeCloseTo(TimeSpan.FromSeconds(240), TimeSpan.FromMilliseconds(1));
        (await _repository.GetByIdAsync(stoppageEvent.Id))!.NormalizedMatchTime!.Value
            .Should().BeCloseTo(TimeSpan.FromSeconds(480), TimeSpan.FromMilliseconds(1));
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.NormalizeMatchEventsTimeAsync"/> raises P0001 and leaves events untouched
    /// when the target team's period has anchors but no valid active segment (an unpaired PeriodStart -> StoppageEnd timeline),
    /// instead of treating the PeriodStart -> StoppageEnd interval as active play.
    /// </summary>
    [Fact]
    public async Task NormalizeMatchEventsTimeAsync_ShouldRaiseP0001_WhenPeriodHasNoValidActiveSegment()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var homeTeamId = await GetHomeTeamIdAsync(context.MatchId);
        var start = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);

        await InsertAnchorsAsync(context.MatchId, homeTeamId,
            (TimeAnchorType.PeriodStart, start),
            (TimeAnchorType.StoppageEnd, start.AddMinutes(5)));

        var gameEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        gameEvent.EventTimestamp = start.AddMinutes(3);
        await _repository.UpsertAsync(context.MatchId, [gameEvent]);

        // Act
        var act = async () => await _repository.NormalizeMatchEventsTimeAsync(context.MatchId, homeTeamId);

        // Assert
        (await act.Should().ThrowAsync<PostgresException>()).Which.SqlState.Should().Be("P0001");
        (await _repository.GetByIdAsync(gameEvent.Id))!.NormalizedMatchTime
            .Should().Be(gameEvent.NormalizedMatchTime);
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.NormalizeMatchEventsTimeAsync"/> orders anchors sharing a timestamp
    /// closing types first (parity with <c>TimeNormalizationService</c>): a StoppageEnd inserted before a StoppageStart at the
    /// same instant is a zero-length stoppage, so the period has 10 active minutes, K = 8 / 10 = 0.8 and an event at 7m
    /// gets 420 s * 0.8 = 336 s.
    /// </summary>
    [Fact]
    public async Task NormalizeMatchEventsTimeAsync_ShouldOrderClosingAnchorsFirst_WhenAnchorsShareTimestamp()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var homeTeamId = await GetHomeTeamIdAsync(context.MatchId);
        await SetNominalPeriodMinutesAsync(context.MatchId, 8);
        var start = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);

        await InsertAnchorsAsync(context.MatchId, homeTeamId,
            (TimeAnchorType.PeriodStart, start),
            (TimeAnchorType.StoppageEnd, start.AddMinutes(5)),
            (TimeAnchorType.StoppageStart, start.AddMinutes(5)),
            (TimeAnchorType.PeriodEnd, start.AddMinutes(10)));

        var gameEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        gameEvent.EventTimestamp = start.AddMinutes(7);
        await _repository.UpsertAsync(context.MatchId, [gameEvent]);

        // Act
        await _repository.NormalizeMatchEventsTimeAsync(context.MatchId, homeTeamId);

        // Assert
        (await _repository.GetByIdAsync(gameEvent.Id))!.NormalizedMatchTime!.Value
            .Should().BeCloseTo(TimeSpan.FromSeconds(336), TimeSpan.FromMilliseconds(1));
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.NormalizeMatchEventsTimeAsync"/> does not borrow the other team's anchors:
    /// normalizing a team with events but without its own anchors raises P0001 even when the opponent has anchors.
    /// </summary>
    [Fact]
    public async Task NormalizeMatchEventsTimeAsync_ShouldRaiseP0001_WhenOnlyOpponentHasAnchors()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var guest = await SeedGuestTeamLineupAsync(context.MatchId);
        var homeTeamId = await GetHomeTeamIdAsync(context.MatchId);
        var start = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);

        await InsertAnchorsAsync(context.MatchId, homeTeamId,
            (TimeAnchorType.PeriodStart, start),
            (TimeAnchorType.PeriodEnd, start.AddMinutes(10)));

        var guestEvent = CreateEventModel(guest.LineupId, context.DefinitionId);
        guestEvent.EventTimestamp = start.AddMinutes(5);
        await _repository.UpsertAsync(context.MatchId, [guestEvent]);

        // Act
        var act = async () => await _repository.NormalizeMatchEventsTimeAsync(context.MatchId, guest.TeamId);

        // Assert
        (await act.Should().ThrowAsync<PostgresException>()).Which.SqlState.Should().Be("P0001");
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.NormalizeMatchEventsTimeAsync"/> rejects a period that contains target
    /// team events but no target team anchors, even when the target team has anchors for another period and the opponent
    /// has anchors for the missing period, and that the whole normalization is rolled back.
    /// </summary>
    [Fact]
    public async Task NormalizeMatchEventsTimeAsync_ShouldRaiseP0001_WhenTargetTeamEventPeriodHasNoTargetTeamAnchors()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var guest = await SeedGuestTeamLineupAsync(context.MatchId);
        var homeTeamId = await GetHomeTeamIdAsync(context.MatchId);
        var start = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);
        var secondPeriodStart = start.AddMinutes(15);

        await InsertPeriodAnchorsAsync(context.MatchId, homeTeamId, 1,
            (TimeAnchorType.PeriodStart, start),
            (TimeAnchorType.PeriodEnd, start.AddMinutes(10)));
        await InsertPeriodAnchorsAsync(context.MatchId, guest.TeamId, 2,
            (TimeAnchorType.PeriodStart, secondPeriodStart),
            (TimeAnchorType.PeriodEnd, secondPeriodStart.AddMinutes(10)));

        var firstPeriodEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        firstPeriodEvent.EventTimestamp = start.AddMinutes(5);
        var secondPeriodEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        secondPeriodEvent.PeriodNumber = 2;
        secondPeriodEvent.EventTimestamp = secondPeriodStart.AddMinutes(5);
        await _repository.UpsertAsync(context.MatchId, [firstPeriodEvent, secondPeriodEvent]);

        // Act
        var act = async () => await _repository.NormalizeMatchEventsTimeAsync(context.MatchId, homeTeamId);

        // Assert
        (await act.Should().ThrowAsync<PostgresException>()).Which.SqlState.Should().Be("P0001");

        (await _repository.GetByIdAsync(firstPeriodEvent.Id))!.NormalizedMatchTime
            .Should().Be(firstPeriodEvent.NormalizedMatchTime);
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.NormalizeMatchEventsTimeAsync"/> is a no-op when the target team has
    /// no game events, whether or not the target team has (possibly incomplete) anchors, and that opponent events are untouched.
    /// </summary>
    /// <param name="withTargetTeamAnchors">Whether the target team has an incomplete anchor timeline.</param>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task NormalizeMatchEventsTimeAsync_ShouldBeNoOp_WhenTargetTeamHasNoEvents(bool withTargetTeamAnchors)
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var guest = await SeedGuestTeamLineupAsync(context.MatchId);
        var homeTeamId = await GetHomeTeamIdAsync(context.MatchId);
        var start = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);

        if (withTargetTeamAnchors)
        {
            await InsertAnchorsAsync(context.MatchId, homeTeamId, (TimeAnchorType.PeriodStart, start));
        }

        var guestEvent = CreateEventModel(guest.LineupId, context.DefinitionId);
        guestEvent.EventTimestamp = start.AddMinutes(5);
        await _repository.UpsertAsync(context.MatchId, [guestEvent]);

        // Act
        var act = async () => await _repository.NormalizeMatchEventsTimeAsync(context.MatchId, homeTeamId);

        // Assert
        await act.Should().NotThrowAsync();

        (await _repository.GetByIdAsync(guestEvent.Id))!.NormalizedMatchTime
            .Should().Be(guestEvent.NormalizedMatchTime);
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.UpsertAsync"/> correctly persists and retrieves both general location 
    /// coordinates and shot coordinates when the event definition has <c>isshot = true</c>.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldPersistAndRetrieveShotCoordinates_WhenEventIsShot()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync(isShotDefinition: true);
        var gameEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        gameEvent.LocationX = 4.50m;
        gameEvent.LocationY = 8.25m;
        gameEvent.ShotLocationX = 12.30m;
        gameEvent.ShotLocationY = 45.60m;

        // Act
        await _repository.UpsertAsync(context.MatchId, [gameEvent]);

        // Assert
        var persisted = await _repository.GetByIdAsync(gameEvent.Id);
        persisted.Should().NotBeNull();
        persisted!.LocationX.Should().Be(4.50m);
        persisted.LocationY.Should().Be(8.25m);
        persisted.ShotLocationX.Should().Be(12.30m, "shotlocationx must be saved when isshot = true");
        persisted.ShotLocationY.Should().Be(45.60m, "shotlocationy must be saved when isshot = true");
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.UpsertAsync"/> automatically masks shot coordinates
    /// (sets <c>shotlocationx</c> and <c>shotlocationy</c> to <c>null</c>) when the referenced event definition 
    /// has <c>isshot = false</c>, even if non-null shot coordinates were passed in the model.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldMaskShotCoordinatesToNull_WhenEventDefinitionIsNotShot()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync(isShotDefinition: false);
        var gameEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        gameEvent.LocationX = 14.50m;
        gameEvent.LocationY = 28.25m;
        gameEvent.ShotLocationX = 99.99m; // Accidental client payload
        gameEvent.ShotLocationY = 88.88m;

        // Act
        await _repository.UpsertAsync(context.MatchId, [gameEvent]);

        // Assert
        var persisted = await _repository.GetByIdAsync(gameEvent.Id);
        persisted.Should().NotBeNull();
        persisted!.LocationX.Should().Be(14.50m, "general action location must be preserved");
        persisted.LocationY.Should().Be(28.25m, "general action location must be preserved");
        persisted.ShotLocationX.Should().BeNull("shotlocationx must be masked to NULL when isshot = false");
        persisted.ShotLocationY.Should().BeNull("shotlocationy must be masked to NULL when isshot = false");
    }

    #endregion

    #region Cross-Match Guard Tests

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.UpsertAsync"/> rejects events referencing a lineup entry of another match
    /// and persists nothing.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldRaiseP0001_WhenLineupBelongsToAnotherMatch()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var foreign = await SeedEventEnvironmentAsync();
        var gameEvent = CreateEventModel(foreign.LineupId, foreign.DefinitionId);

        // Act
        var act = async () => await _repository.UpsertAsync(context.MatchId, [gameEvent]);

        // Assert
        var exception = await act.Should().ThrowAsync<PostgresException>();
        exception.Which.SqlState.Should().Be("P0001");
        (await _repository.GetByIdAsync(gameEvent.Id)).Should().BeNull();
    }

    /// <summary>
    /// Verifies that an existing event of another match cannot be hijacked by reusing its ID with a lineup entry
    /// of the target match: the upsert is rejected and the original event stays untouched.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldRaiseP0001AndKeepOriginal_WhenEventIdBelongsToAnotherMatch()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var foreign = await SeedEventEnvironmentAsync();
        var foreignEvent = CreateEventModel(foreign.LineupId, foreign.DefinitionId);
        await _repository.UpsertAsync(foreign.MatchId, [foreignEvent]);

        var hijack = CreateEventModel(context.LineupId, context.DefinitionId);
        hijack.Id = foreignEvent.Id;
        hijack.PeriodNumber = 2;

        // Act
        var act = async () => await _repository.UpsertAsync(context.MatchId, [hijack]);

        // Assert
        var exception = await act.Should().ThrowAsync<PostgresException>();
        exception.Which.SqlState.Should().Be("P0001");

        var persisted = await _repository.GetByIdAsync(foreignEvent.Id);
        persisted.Should().NotBeNull();
        persisted!.MatchLineupId.Should().Be(foreign.LineupId);
        persisted.PeriodNumber.Should().Be(foreignEvent.PeriodNumber);
    }

    /// <summary>
    /// Verifies that a mixed batch is rejected atomically when one item hijacks an event of another match:
    /// the valid item of the same batch is not persisted either.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldRollBackWholeBatch_WhenOneItemHijacksForeignEvent()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var foreign = await SeedEventEnvironmentAsync();
        var foreignEvent = CreateEventModel(foreign.LineupId, foreign.DefinitionId);
        await _repository.UpsertAsync(foreign.MatchId, [foreignEvent]);

        var validEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        var hijack = CreateEventModel(context.LineupId, context.DefinitionId);
        hijack.Id = foreignEvent.Id;

        // Act
        var act = async () => await _repository.UpsertAsync(context.MatchId, [validEvent, hijack]);

        // Assert
        await act.Should().ThrowAsync<PostgresException>().Where(e => e.SqlState == "P0001");
        (await _repository.GetByIdAsync(validEvent.Id)).Should().BeNull();
    }

    /// <summary>
    /// Verifies that an existing event of the target match is updated in place (legitimate edit).
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldUpdateExistingEvent_WhenEventBelongsToTargetMatch()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var gameEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        await _repository.UpsertAsync(context.MatchId, [gameEvent]);
        gameEvent.PeriodNumber = 2;

        // Act
        var result = await _repository.UpsertAsync(context.MatchId, [gameEvent]);

        // Assert
        result.Should().ContainSingle().Which.PeriodNumber.Should().Be(2);
        (await _repository.GetByIdAsync(gameEvent.Id))!.PeriodNumber.Should().Be(2);
    }

    /// <summary>
    /// Verifies that an empty batch is a no-op and returns an empty result.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldReturnEmpty_WhenBatchIsEmpty()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();

        // Act
        var result = await _repository.UpsertAsync(context.MatchId, []);

        // Assert
        result.Should().BeEmpty();
    }

    #endregion

    #region Team Scope Guard Tests

    /// <summary>
    /// Verifies that a team-scoped upsert persists and updates events whose lineup entries belong to the scoped team.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldPersistAndUpdate_WhenLineupBelongsToScopedTeam()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        await SeedGuestTeamLineupAsync(context.MatchId);
        var homeTeamId = await GetHomeTeamIdAsync(context.MatchId);
        var gameEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        await _repository.UpsertAsync(context.MatchId, [gameEvent], homeTeamId);
        gameEvent.PeriodNumber = 2;

        // Act
        var result = await _repository.UpsertAsync(context.MatchId, [gameEvent], homeTeamId);

        // Assert
        result.Should().ContainSingle().Which.PeriodNumber.Should().Be(2);
        (await _repository.GetByIdAsync(gameEvent.Id))!.PeriodNumber.Should().Be(2);
    }

    /// <summary>
    /// Verifies that a team-scoped upsert rejects a lineup entry of the other team of the same match and persists nothing.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldRaiseP0001_WhenLineupBelongsToOtherTeamOfScope()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var guest = await SeedGuestTeamLineupAsync(context.MatchId);
        var homeTeamId = await GetHomeTeamIdAsync(context.MatchId);
        var gameEvent = CreateEventModel(guest.LineupId, context.DefinitionId);

        // Act
        var act = async () => await _repository.UpsertAsync(context.MatchId, [gameEvent], homeTeamId);

        // Assert
        await act.Should().ThrowAsync<PostgresException>().Where(e => e.SqlState == "P0001");
        (await _repository.GetByIdAsync(gameEvent.Id)).Should().BeNull();
    }

    /// <summary>
    /// Verifies that a team-scoped upsert cannot take over an existing event of the other team by reusing its ID
    /// with a lineup entry of the scoped team: the batch is rejected atomically and the original event stays untouched.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldRaiseP0001AndKeepOriginal_WhenEventIdBelongsToOtherTeamOfScope()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var guest = await SeedGuestTeamLineupAsync(context.MatchId);
        var homeTeamId = await GetHomeTeamIdAsync(context.MatchId);
        var guestEvent = CreateEventModel(guest.LineupId, context.DefinitionId);
        await _repository.UpsertAsync(context.MatchId, [guestEvent], guest.TeamId);

        var validEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        var hijack = CreateEventModel(context.LineupId, context.DefinitionId);
        hijack.Id = guestEvent.Id;
        hijack.PeriodNumber = 2;

        // Act
        var act = async () => await _repository.UpsertAsync(context.MatchId, [validEvent, hijack], homeTeamId);

        // Assert
        await act.Should().ThrowAsync<PostgresException>().Where(e => e.SqlState == "P0001");
        (await _repository.GetByIdAsync(validEvent.Id)).Should().BeNull();

        var persisted = await _repository.GetByIdAsync(guestEvent.Id);
        persisted!.MatchLineupId.Should().Be(guest.LineupId);
        persisted.PeriodNumber.Should().Be(guestEvent.PeriodNumber);
    }

    /// <summary>
    /// Verifies that a match-wide upsert (no team scope) can still move an event between teams of the same match,
    /// which match managers are allowed to do.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldAllowCrossTeamUpdate_WhenTeamScopeIsNotProvided()
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        var guest = await SeedGuestTeamLineupAsync(context.MatchId);
        var gameEvent = CreateEventModel(guest.LineupId, context.DefinitionId);
        await _repository.UpsertAsync(context.MatchId, [gameEvent]);
        gameEvent.MatchLineupId = context.LineupId;

        // Act
        var result = await _repository.UpsertAsync(context.MatchId, [gameEvent]);

        // Assert
        result.Should().ContainSingle().Which.MatchLineupId.Should().Be(context.LineupId);
    }

    #endregion

    #region FoulImpact Tests

    /// <summary>
    /// Verifies that both detailed game event queries and match timelines expose the event definition's
    /// <c>FoulImpact</c> and <c>PenaltyDurationSeconds</c>, preserving defaults when unset.
    /// </summary>
    [Theory]
    [InlineData(FoulImpact.None, null)]
    [InlineData(FoulImpact.PersonalFoul, 18)]
    public async Task GetByIdWithDetailsAndMatchEvents_ShouldReturnFoulImpactAndPenaltyDuration_FromEventDefinition(
        FoulImpact expectedImpact, int? expectedDuration)
    {
        // Arrange
        var context = await SeedEventEnvironmentAsync();
        if (expectedImpact != FoulImpact.None || expectedDuration.HasValue)
        {
            using var conn = Fixture.ConnectionFactory.CreateConnection();
            await conn.ExecuteAsync(
                "UPDATE public.eventdefinitions SET foulimpact = @impact, penaltydurationseconds = @duration WHERE id = @id",
                new { id = context.DefinitionId, impact = (int)expectedImpact, duration = expectedDuration });
        }

        var gameEvent = CreateEventModel(context.LineupId, context.DefinitionId);
        await _repository.UpsertAsync(context.MatchId, [gameEvent]);

        // Act
        var detailed = await _repository.GetByIdWithDetailsAsync(gameEvent.Id);
        var timeline = (await _repository.GetMatchEventsAsync(context.MatchId)).ToList();

        // Assert
        detailed.Should().NotBeNull();
        detailed!.FoulImpact.Should().Be(expectedImpact);
        detailed.PenaltyDurationSeconds.Should().Be(expectedDuration);

        var fromTimeline = timeline.Should().ContainSingle(e => e.Id == gameEvent.Id).Subject;
        fromTimeline.FoulImpact.Should().Be(expectedImpact);
        fromTimeline.PenaltyDurationSeconds.Should().Be(expectedDuration);
    }

    #endregion

    #region Seed Helpers

    /// <summary>
    /// Seeds the environment for integration tests using safe SQL insertion patterns.
    /// </summary>
    /// <param name="isShotDefinition">Specifies whether the seeded event definition represents a shot action.</param>
    private async Task<(Guid MatchId, Guid LineupId, Guid DefinitionId, Guid SportId)> SeedEventEnvironmentAsync(bool isShotDefinition = true)
    {
        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        await using var transaction = await conn.BeginTransactionAsync();

        var suffix = Guid.NewGuid().ToString("N")[..6];

        // Geography
        await conn.ExecuteAsync(@"
            INSERT INTO public.countries (name, code) 
            SELECT 'Ukraine', 'UA' WHERE NOT EXISTS (SELECT 1 FROM public.countries WHERE name = 'Ukraine')",
            transaction: transaction);
        var countryId = await conn.QuerySingleAsync<int>("SELECT id FROM public.countries WHERE name = 'Ukraine'", transaction: transaction);

        await conn.ExecuteAsync(@"
            INSERT INTO public.regions (countryid, name) 
            SELECT @cid, 'Dnipro Region' WHERE NOT EXISTS (SELECT 1 FROM public.regions WHERE name = 'Dnipro Region' AND countryid = @cid)",
            new { cid = countryId }, transaction: transaction);
        var regionId = await conn.QuerySingleAsync<int>("SELECT id FROM public.regions WHERE name = 'Dnipro Region'", transaction: transaction);

        var cityId = Guid.Parse("11111111-1111-1111-1111-111111111111");
        await conn.ExecuteAsync(@"
            INSERT INTO public.cities (id, regionid, name) 
            SELECT @id, @rid, 'Dnipro' WHERE NOT EXISTS (SELECT 1 FROM public.cities WHERE id = @id)",
            new { id = cityId, rid = regionId }, transaction: transaction);

        // User
        var userId = "auth0|integration-tester";
        await conn.ExecuteAsync(@"
            INSERT INTO public.users (id, email, displayname, createdat) 
            SELECT @id, 'test@tta.com', 'Tester', NOW() WHERE NOT EXISTS (SELECT 1 FROM public.users WHERE id = @id)",
            new { id = userId }, transaction: transaction);

        // Sport & SportConfiguration
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        var sportName = $"Sport_{suffix}";
        var shortName = suffix[..3].ToUpper();

        await conn.ExecuteAsync(@"
            INSERT INTO public.sports (id, name, shortname, defaultconfigid) 
            VALUES (@id, @name, @shortName, @configId)",
            new { id = sportId, name = sportName, shortName, configId }, transaction: transaction);

        await conn.ExecuteAsync(@"
            INSERT INTO public.sportconfigurations (id, sportid, usescleantime, periodscount, perioddurationminutes, fieldsize, rosterlimit, lineuplimit, activeplayerslimit, playground, fieldlength, fieldwidth) 
            VALUES (@id, @sid, false, 2, 45, '105x68', 25, 11, 7, 'Playground', 25, 20)",
            new { id = configId, sid = sportId }, transaction: transaction);

        // Transactional Data
        var clubId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.clubs (id, cityid, name, createdat) VALUES (@id, @cityid, @name, NOW())",
            new { id = clubId, cityid = cityId, name = $"Club_{suffix}" }, transaction: transaction);

        var tournamentId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.tournaments (id, sportid, configurationid, cityid, ownerid, name, startdate, createdat) 
            VALUES (@id, @sid, @configId, @cityid, @oid, @name, NOW(), NOW())",
            new { id = tournamentId, sid = sportId, configId, cityid = cityId, oid = userId, name = $"Tournament_{suffix}" }, transaction: transaction);

        var teamId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.teams (id, clubid, sportid, name, gender, createdat) VALUES (@id, @cid, @sid, @name, 0, NOW())",
            new { id = teamId, cid = clubId, sid = sportId, name = $"Team_{suffix}" }, transaction: transaction);

        var playerId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.players (id, homeclubid, firstname, lastname, birthdate, gender, createdat) VALUES (@id, @cid, 'Test', @name, '2000-01-01', 0, NOW())",
            new { id = playerId, cid = clubId, name = $"Player_{suffix}" }, transaction: transaction);

        var posId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.playerpositiondefinitions (id, sportid, name, shortname) 
            VALUES (@id, @sid, 'Forward', 'FW')",
            new { id = posId, sid = sportId }, transaction: transaction);

        var rosterId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.playerrosters (id, playerid, tournamentid, teamid, number, positionid, createdat) 
            VALUES (@id, @pid, @tid, @teamid, 10, @posid, NOW())",
            new { id = rosterId, pid = playerId, tid = tournamentId, teamid = teamId, posid = posId }, transaction: transaction);

        var matchId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.matches (id, tournamentid, hometeamid, guestteamid, scheduledat, createdat) 
            VALUES (@id, @tid, @teamid, @teamid, NOW(), NOW())",
            new { id = matchId, tid = tournamentId, teamid = teamId }, transaction: transaction);

        var lineupId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid) 
            VALUES (@id, @mid, @rid, 10, @posid)",
            new { id = lineupId, mid = matchId, rid = rosterId, posid = posId }, transaction: transaction);

        var defId = Guid.NewGuid();
        var defName = isShotDefinition ? "Goal" : "Exclusion";
        var defShortName = isShotDefinition ? "G" : "EX";
        var defScore = isShotDefinition ? 1 : 0;

        await conn.ExecuteAsync(@"
            INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, isshot, score, createdat) 
            VALUES (@id, @sid, @name, @shortName, @isPositive, @isShot, @score, NOW())",
            new { id = defId, sid = sportId, name = defName, shortName = defShortName, isPositive = isShotDefinition, isShot = isShotDefinition, score = defScore }, transaction: transaction);

        await transaction.CommitAsync();

        return (matchId, lineupId, defId, sportId);
    }

    /// <summary>
    /// Adds a distinct guest team (with a rostered player and a match lineup entry) to a match seeded by
    /// <see cref="SeedEventEnvironmentAsync"/>, whose home and guest team are initially the same.
    /// </summary>
    /// <param name="matchId">The seeded match identifier.</param>
    /// <returns>The guest team identifier and its lineup entry identifier.</returns>
    private async Task<(Guid TeamId, Guid LineupId)> SeedGuestTeamLineupAsync(Guid matchId)
    {
        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        await using var transaction = await conn.BeginTransactionAsync();

        var guestTeamId = Guid.NewGuid();
        var playerId = Guid.NewGuid();
        var rosterId = Guid.NewGuid();
        var lineupId = Guid.NewGuid();
        var suffix = Guid.NewGuid().ToString("N")[..6];

        await conn.ExecuteAsync(@"
            INSERT INTO public.teams (id, clubid, sportid, name, gender, createdat)
            SELECT @gid, t.clubid, t.sportid, @name, 0, NOW()
            FROM public.teams t JOIN public.matches m ON m.hometeamid = t.id
            WHERE m.id = @mid;

            UPDATE public.matches SET guestteamid = @gid WHERE id = @mid;

            INSERT INTO public.players (id, homeclubid, firstname, lastname, birthdate, gender, createdat)
            SELECT @pid, t.clubid, 'Guest', @name, '2000-01-01', 0, NOW()
            FROM public.teams t WHERE t.id = @gid;

            INSERT INTO public.playerrosters (id, playerid, tournamentid, teamid, number, positionid, createdat)
            SELECT @rid, @pid, m.tournamentid, @gid, 7, ml.positionid, NOW()
            FROM public.matches m JOIN public.matchlineups ml ON ml.matchid = m.id
            WHERE m.id = @mid
            LIMIT 1;

            INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid)
            SELECT @lid, @mid, pr.id, 7, pr.positionid
            FROM public.playerrosters pr WHERE pr.id = @rid;",
            new { gid = guestTeamId, mid = matchId, pid = playerId, rid = rosterId, lid = lineupId, name = $"Guest_{suffix}" },
            transaction: transaction);

        await transaction.CommitAsync();
        return (guestTeamId, lineupId);
    }

    /// <summary>
    /// Retrieves the home team identifier of a match.
    /// </summary>
    private async Task<Guid> GetHomeTeamIdAsync(Guid matchId)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        return await conn.QuerySingleAsync<Guid>("SELECT hometeamid FROM public.matches WHERE id = @mid;", new { mid = matchId });
    }

    /// <summary>
    /// Sets the nominal period duration of the sport configuration used by the match (unique per seed).
    /// </summary>
    private async Task SetNominalPeriodMinutesAsync(Guid matchId, int minutes)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(@"
            UPDATE public.sportconfigurations sc
            SET perioddurationminutes = @minutes
            FROM public.tournaments t JOIN public.matches m ON m.tournamentid = t.id
            WHERE m.id = @mid AND sc.id = t.configurationid;",
            new { mid = matchId, minutes });
    }

    /// <summary>
    /// Inserts period 1 time anchors for a team perspective of a match.
    /// </summary>
    private Task InsertAnchorsAsync(Guid matchId, Guid teamId, params (TimeAnchorType Type, DateTime Timestamp)[] anchors)
        => InsertPeriodAnchorsAsync(matchId, teamId, 1, anchors);

    /// <summary>
    /// Inserts time anchors of the given period for a team perspective of a match.
    /// </summary>
    private async Task InsertPeriodAnchorsAsync(
        Guid matchId, Guid teamId, int periodNumber, params (TimeAnchorType Type, DateTime Timestamp)[] anchors)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        foreach (var (type, timestamp) in anchors)
        {
            await conn.ExecuteAsync(@"
                INSERT INTO public.timeanchors (id, matchid, teamid, periodnumber, type, timestamp)
                VALUES (@id, @mid, @tid, @period, @type, @ts);",
                new { id = Guid.NewGuid(), mid = matchId, tid = teamId, period = periodNumber, type = (int)type, ts = timestamp });
        }
    }

    /// <summary>
    /// Creates a standard <see cref="GameEvent"/> model for testing.
    /// </summary>
    private static GameEvent CreateEventModel(Guid lineupId, Guid definitionId)
    {
        return new GameEvent
        {
            Id = Guid.NewGuid(),
            MatchLineupId = lineupId,
            EventDefinitionId = definitionId,
            PeriodNumber = 1,
            EventTimestamp = DateTime.UtcNow,
            NormalizedMatchTime = TimeSpan.FromMinutes(15),
            IsLeadToGoal = false,
            CreatedAt = DateTime.UtcNow
        };
    }

    #endregion
}