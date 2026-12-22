using FluentValidation.TestHelper;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.GameEvents.Validators;

namespace TTA.BusinessLogic.Tests.Features.GameEvents.Validators;

/// <summary>
/// Unit tests for the <see cref="UpdateGameEventRequestValidator"/> class.
/// Validates rules for updating existing game event data.
/// </summary>
public class UpdateGameEventRequestValidatorTests
{
    private readonly UpdateGameEventRequestValidator _validator;

    /// <summary>
    /// Initializes a new instance of the <see cref="UpdateGameEventRequestValidatorTests"/> class.
    /// </summary>
    public UpdateGameEventRequestValidatorTests()
    {
        _validator = new UpdateGameEventRequestValidator();
    }

    /// <summary>
    /// Verifies that the validator does not return any errors for a valid update request.
    /// </summary>
    [Fact]
    public void Validator_Should_NotHaveErrors_When_RequestIsValid()
    {
        // Arrange
        var request = new UpdateGameEventRequest(
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 2,
            IsLeadToGoal: true,
            LocationX: 45.00m,
            LocationY: 55.00m,
            ShotLocationX: 10.50m,
            ShotLocationY: 20.00m
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="UpdateGameEventRequest.EventDefinitionId"/> is empty.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_EventDefinitionIdIsEmpty()
    {
        // Arrange
        var request = new UpdateGameEventRequest(
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.Empty,
            PeriodNumber: 1,
            IsLeadToGoal: false
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.EventDefinitionId)
            .WithErrorMessage("Event definition is required.");
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="UpdateGameEventRequest.PeriodNumber"/> is not positive.
    /// </summary>
    [Theory]
    [InlineData(0)]
    [InlineData(-1)]
    public void Validator_Should_HaveError_When_PeriodNumberIsInvalid(int invalidPeriod)
    {
        // Arrange
        var request = new UpdateGameEventRequest(
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: invalidPeriod,
            IsLeadToGoal: false
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.PeriodNumber)
            .WithErrorMessage("Period number must be greater than zero.");
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="UpdateGameEventRequest.MatchLineupId"/> 
    /// is explicitly set to an empty GUID.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_MatchLineupIdIsEmpty()
    {
        // Arrange
        var request = new UpdateGameEventRequest(
            MatchLineupId: Guid.Empty,
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            IsLeadToGoal: false
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.MatchLineupId)
            .WithErrorMessage("MatchLineupId cannot be an empty GUID.");
    }

    /// <summary>
    /// Verifies that validation fails when updated field location coordinates are outside 0.00-100.00 percentage bounds.
    /// </summary>
    [Theory]
    [InlineData(-5.0, 50.0)]
    [InlineData(105.0, 50.0)]
    public void Validator_Should_HaveError_When_LocationXIsInvalid(decimal invalidX, decimal validY)
    {
        // Arrange
        var request = new UpdateGameEventRequest(
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            IsLeadToGoal: false,
            LocationX: invalidX,
            LocationY: validY
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.LocationX)
            .WithErrorMessage("LocationX must be between 0.00 and 100.00.");
    }

    /// <summary>
    /// Verifies that validation fails when updated shot target frame coordinates are outside 0.00-100.00 percentage bounds.
    /// </summary>
    [Theory]
    [InlineData(-5.0, 50.0)]
    [InlineData(105.0, 50.0)]
    public void Validator_Should_HaveError_When_ShotLocationXIsInvalid(decimal invalidShotX, decimal validShotY)
    {
        // Arrange
        var request = new UpdateGameEventRequest(
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            IsLeadToGoal: false,
            ShotLocationX: invalidShotX,
            ShotLocationY: validShotY
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.ShotLocationX)
            .WithErrorMessage("ShotLocationX must be between 0.00 and 100.00.");
    }

    /// <summary>
    /// Verifies that validation fails when updated coordinates have more than two decimal places.
    /// </summary>
    /// <param name="invalidValue">Coordinate value with 3 decimal places.</param>
    [Theory]
    [InlineData(45.678)]
    public void Validator_Should_HaveError_When_CoordinatesHaveMoreThanTwoDecimalPlaces(decimal invalidValue)
    {
        // Arrange - LocationX
        var requestLocationX = new UpdateGameEventRequest(
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            IsLeadToGoal: false,
            LocationX: invalidValue
        );

        // Act & Assert LocationX
        var resultLocationX = _validator.TestValidate(requestLocationX);
        resultLocationX.ShouldHaveValidationErrorFor(x => x.LocationX)
            .WithErrorMessage("LocationX cannot have more than 2 decimal places.");

        // Arrange - LocationY
        var requestLocationY = new UpdateGameEventRequest(
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            IsLeadToGoal: false,
            LocationY: invalidValue
        );

        // Act & Assert LocationY
        var resultLocationY = _validator.TestValidate(requestLocationY);
        resultLocationY.ShouldHaveValidationErrorFor(x => x.LocationY)
            .WithErrorMessage("LocationY cannot have more than 2 decimal places.");

        // Arrange - ShotLocationX
        var requestShotX = new UpdateGameEventRequest(
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            IsLeadToGoal: false,
            ShotLocationX: invalidValue
        );

        // Act & Assert ShotLocationX
        var resultShotX = _validator.TestValidate(requestShotX);
        resultShotX.ShouldHaveValidationErrorFor(x => x.ShotLocationX)
            .WithErrorMessage("ShotLocationX cannot have more than 2 decimal places.");

        // Arrange - ShotLocationY
        var requestShotY = new UpdateGameEventRequest(
            MatchLineupId: Guid.NewGuid(),
            EventDefinitionId: Guid.NewGuid(),
            PeriodNumber: 1,
            IsLeadToGoal: false,
            ShotLocationY: invalidValue
        );

        // Act & Assert ShotLocationY
        var resultShotY = _validator.TestValidate(requestShotY);
        resultShotY.ShouldHaveValidationErrorFor(x => x.ShotLocationY)
            .WithErrorMessage("ShotLocationY cannot have more than 2 decimal places.");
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
    private static UpdateGameEventRequest CreateValidRequest()
        => new(Guid.NewGuid(), Guid.NewGuid(), 1, false);
}