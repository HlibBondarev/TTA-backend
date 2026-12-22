using FluentValidation.TestHelper;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.GameEvents.Validators;

namespace TTA.BusinessLogic.Tests.Features.GameEvents.Validators;

/// <summary>
/// Unit tests for the <see cref="CreateGameEventRequestValidator"/> class.
/// Validates business rules for creating a new game event request.
/// </summary>
public class CreateGameEventRequestValidatorTests
{
    private readonly CreateGameEventRequestValidator _validator;

    /// <summary>
    /// Initializes a new instance of the <see cref="CreateGameEventRequestValidatorTests"/> class.
    /// </summary>
    public CreateGameEventRequestValidatorTests()
    {
        _validator = new CreateGameEventRequestValidator();
    }

    /// <summary>
    /// Verifies that the validator does not return any errors for a valid request with current or past timestamp.
    /// </summary>
    [Fact]
    public void Validator_Should_NotHaveErrors_When_RequestIsValid()
    {
        // Arrange
        var request = new CreateGameEventRequest(
            Id: Guid.NewGuid(),
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            EventTimestamp: DateTime.UtcNow.AddMinutes(-10),
            IsLeadToGoal: false
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="CreateGameEventRequest.Id"/> is empty.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_IdIsEmpty()
    {
        // Arrange
        var request = new CreateGameEventRequest(
            Id: Guid.Empty,
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            EventTimestamp: DateTime.UtcNow,
            IsLeadToGoal: false
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.Id)
            .WithErrorMessage("Game event ID is required.");
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="CreateGameEventRequest.EventDefinitionId"/> is empty.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_EventDefinitionIdIsEmpty()
    {
        // Arrange
        var request = new CreateGameEventRequest(
            Id: Guid.NewGuid(),
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.Empty,
            PeriodNumber: 1,
            EventTimestamp: DateTime.UtcNow,
            IsLeadToGoal: false
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.EventDefinitionId)
            .WithErrorMessage("Event definition is required.");
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="CreateGameEventRequest.MatchLineupId"/> is empty.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_MatchLineupIdIsEmpty()
    {
        // Arrange
        var request = new CreateGameEventRequest(
            Id: Guid.NewGuid(),
            MatchLineupId: Guid.Empty,
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            EventTimestamp: DateTime.UtcNow,
            IsLeadToGoal: false
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.MatchLineupId)
            .WithErrorMessage("MatchLineupId cannot be an empty GUID.");
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="CreateGameEventRequest.PeriodNumber"/> is zero or negative.
    /// </summary>
    /// <param name="invalidPeriod">The invalid period number value to test.</param>
    [Theory]
    [InlineData(0)]
    [InlineData(-1)]
    public void Validator_Should_HaveError_When_PeriodNumberIsInvalid(int invalidPeriod)
    {
        // Arrange
        var request = new CreateGameEventRequest(
            Id: Guid.NewGuid(),
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: invalidPeriod,
            EventTimestamp: DateTime.UtcNow,
            IsLeadToGoal: false
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.PeriodNumber)
            .WithErrorMessage("Period number must be greater than zero.");
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="CreateGameEventRequest.EventTimestamp"/> is default/empty.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_EventTimestampIsDefault()
    {
        // Arrange
        var request = new CreateGameEventRequest(
            Id: Guid.NewGuid(),
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            EventTimestamp: default,
            IsLeadToGoal: false
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.EventTimestamp)
            .WithErrorMessage("EventTimestamp is required.");
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="CreateGameEventRequest.EventTimestamp"/> is set too far in the future.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_EventTimestampIsInFuture()
    {
        // Arrange
        var request = new CreateGameEventRequest(
            Id: Guid.NewGuid(),
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            EventTimestamp: DateTime.UtcNow.AddMinutes(10),
            IsLeadToGoal: false
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.EventTimestamp)
            .WithErrorMessage("EventTimestamp cannot be in the future.");
    }

    /// <summary>
    /// Verifies that the validator does not return errors when valid coordinates within 0.00-100.00 range are provided.
    /// </summary>
    [Fact]
    public void Validator_Should_NotHaveErrors_When_CoordinatesAreValid()
    {
        // Arrange
        var request = new CreateGameEventRequest(
            Id: Guid.NewGuid(),
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            EventTimestamp: DateTime.UtcNow,
            IsLeadToGoal: false,
            LocationX: 50.25m,
            LocationY: 88.00m,
            ShotLocationX: 12.50m,
            ShotLocationY: 45.00m
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }

    /// <summary>
    /// Verifies that validation fails when LocationX or LocationY coordinates are outside the 0.00-100.00 percentage bounds.
    /// </summary>
    /// <param name="invalidX">Invalid X coordinate.</param>
    /// <param name="invalidY">Invalid Y coordinate.</param>
    [Theory]
    [InlineData(-0.01, 50.00)]
    [InlineData(100.01, 50.00)]
    [InlineData(50.00, -0.01)]
    [InlineData(50.00, 100.01)]
    public void Validator_Should_HaveError_When_CoordinatesAreOutOfBounds(decimal invalidX, decimal invalidY)
    {
        // Arrange
        var request = new CreateGameEventRequest(
            Id: Guid.NewGuid(),
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            EventTimestamp: DateTime.UtcNow,
            IsLeadToGoal: false,
            LocationX: invalidX,
            LocationY: invalidY
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        if (invalidX is < 0 or > 100)
        {
            result.ShouldHaveValidationErrorFor(x => x.LocationX)
                .WithErrorMessage("LocationX must be between 0.00 and 100.00.");
        }

        if (invalidY is < 0 or > 100)
        {
            result.ShouldHaveValidationErrorFor(x => x.LocationY)
                .WithErrorMessage("LocationY must be between 0.00 and 100.00.");
        }
    }

    /// <summary>
    /// Verifies that validation fails when ShotLocationX or ShotLocationY coordinates are outside the 0.00-100.00 percentage bounds.
    /// </summary>
    /// <param name="invalidShotX">Invalid shot target X coordinate.</param>
    /// <param name="invalidShotY">Invalid shot target Y coordinate.</param>
    [Theory]
    [InlineData(-0.01, 50.00)]
    [InlineData(100.01, 50.00)]
    [InlineData(50.00, -0.01)]
    [InlineData(50.00, 100.01)]
    public void Validator_Should_HaveError_When_ShotCoordinatesAreOutOfBounds(decimal invalidShotX, decimal invalidShotY)
    {
        // Arrange
        var request = new CreateGameEventRequest(
            Id: Guid.NewGuid(),
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            EventTimestamp: DateTime.UtcNow,
            IsLeadToGoal: false,
            ShotLocationX: invalidShotX,
            ShotLocationY: invalidShotY
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        if (invalidShotX is < 0 or > 100)
        {
            result.ShouldHaveValidationErrorFor(x => x.ShotLocationX)
                .WithErrorMessage("ShotLocationX must be between 0.00 and 100.00.");
        }

        if (invalidShotY is < 0 or > 100)
        {
            result.ShouldHaveValidationErrorFor(x => x.ShotLocationY)
                .WithErrorMessage("ShotLocationY must be between 0.00 and 100.00.");
        }
    }

    /// <summary>
    /// Verifies that validation fails when ShotLocationX or ShotLocationY coordinates have more than two decimal places.
    /// </summary>
    /// <param name="invalidShotX">Invalid shot target X coordinate with 3 decimal places.</param>
    /// <param name="invalidShotY">Invalid shot target Y coordinate with 3 decimal places.</param>
    [Theory]
    [InlineData(12.345, 50.00)]
    [InlineData(50.00, 45.678)]
    public void Validator_Should_HaveError_When_ShotCoordinatesHaveMoreThanTwoDecimalPlaces(decimal invalidShotX, decimal invalidShotY)
    {
        // Arrange
        var request = new CreateGameEventRequest(
            Id: Guid.NewGuid(),
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            EventTimestamp: DateTime.UtcNow,
            IsLeadToGoal: false,
            ShotLocationX: invalidShotX,
            ShotLocationY: invalidShotY
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        if (invalidShotX == 12.345m)
        {
            result.ShouldHaveValidationErrorFor(x => x.ShotLocationX)
                .WithErrorMessage("ShotLocationX cannot have more than 2 decimal places.");
        }

        if (invalidShotY == 45.678m)
        {
            result.ShouldHaveValidationErrorFor(x => x.ShotLocationY)
                .WithErrorMessage("ShotLocationY cannot have more than 2 decimal places.");
        }
    }

    /// <summary>
    /// Verifies that negative and non-finite video timecodes are rejected.
    /// </summary>
    /// <param name="invalidSeconds">The invalid video timecode.</param>
    [Theory]
    [InlineData(-0.001)]
    [InlineData(double.NaN)]
    [InlineData(double.PositiveInfinity)]
    [InlineData(double.NegativeInfinity)]
    public void Validator_Should_HaveError_When_VideoTimeSecIsInvalid(double invalidSeconds)
    {
        // Arrange
        var request = CreateValidRequest() with { VideoTimeSec = invalidSeconds };

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.VideoTimeSec)
            .WithErrorMessage("VideoTimeSec must be a finite non-negative number of seconds.");
    }

    /// <summary>
    /// Verifies that omitted, zero and positive video timecodes are accepted.
    /// </summary>
    /// <param name="validSeconds">The valid video timecode.</param>
    [Theory]
    [InlineData(null)]
    [InlineData(0d)]
    [InlineData(5400.125)]
    public void Validator_Should_NotHaveError_When_VideoTimeSecIsValidOrOmitted(double? validSeconds)
    {
        // Arrange
        var request = CreateValidRequest() with { VideoTimeSec = validSeconds };

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }

    /// <summary>
    /// Verifies that a clean time outside the range from zero (inclusive) to 24 hours (exclusive) is rejected.
    /// </summary>
    /// <param name="invalidSeconds">The invalid clean time in seconds.</param>
    /// <param name="expectedMessage">The expected validation message.</param>
    [Theory]
    [InlineData(-1, "NormalizedMatchTime cannot be negative.")]
    [InlineData(86400, "NormalizedMatchTime must be shorter than 24 hours.")]
    public void Validator_Should_HaveError_When_NormalizedMatchTimeIsOutOfRange(int invalidSeconds, string expectedMessage)
    {
        // Arrange
        var request = CreateValidRequest() with { NormalizedMatchTime = TimeSpan.FromSeconds(invalidSeconds) };

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.NormalizedMatchTime)
            .WithErrorMessage(expectedMessage);
    }

    /// <summary>
    /// Verifies that the clean time cannot be locked without being provided.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_LockedWithoutNormalizedMatchTime()
    {
        // Arrange
        var request = CreateValidRequest() with { IsNormalizedTimeLocked = true };

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.NormalizedMatchTime)
            .WithErrorMessage("NormalizedMatchTime is required when IsNormalizedTimeLocked is true.");
    }

    /// <summary>
    /// Verifies that a locked clean time at the period start and an unlocked event without clean time are both accepted.
    /// </summary>
    /// <param name="isLocked">Whether the clean time is locked.</param>
    /// <param name="seconds">The clean time in seconds, or <c>null</c> when it is omitted.</param>
    [Theory]
    [InlineData(true, 0)]
    [InlineData(true, 480)]
    [InlineData(false, null)]
    [InlineData(false, 480)]
    public void Validator_Should_NotHaveErrors_When_LockStateIsConsistent(bool isLocked, int? seconds)
    {
        // Arrange
        var request = CreateValidRequest() with
        {
            IsNormalizedTimeLocked = isLocked,
            NormalizedMatchTime = seconds is { } value ? TimeSpan.FromSeconds(value) : null
        };

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }

    /// <summary>
    /// Creates a valid request without video timecode and clean time.
    /// </summary>
    /// <returns>The valid request.</returns>
    private static CreateGameEventRequest CreateValidRequest()
        => new(Guid.NewGuid(), Guid.NewGuid(), Guid.NewGuid(), 1, DateTime.UtcNow.AddMinutes(-10), false);
}