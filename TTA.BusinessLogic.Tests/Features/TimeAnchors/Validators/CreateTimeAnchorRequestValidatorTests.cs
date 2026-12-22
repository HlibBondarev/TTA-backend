using FluentValidation.TestHelper;
using TTA.BusinessLogic.Features.TimeAnchors.DTOs;
using TTA.BusinessLogic.Features.TimeAnchors.Validators;
using TTA.DataAccess.Enums;

namespace TTA.BusinessLogic.Tests.Features.TimeAnchors.Validators;

/// <summary>
/// Unit tests for the <see cref="CreateTimeAnchorRequestValidator"/> class.
/// Validates business rules for creating a new time anchor request.
/// </summary>
public class CreateTimeAnchorRequestValidatorTests
{
    private readonly CreateTimeAnchorRequestValidator _validator;

    /// <summary>
    /// Initializes a new instance of the <see cref="CreateTimeAnchorRequestValidatorTests"/> class.
    /// </summary>
    public CreateTimeAnchorRequestValidatorTests()
    {
        _validator = new CreateTimeAnchorRequestValidator();
    }

    /// <summary>
    /// Verifies that the validator does not return any errors for a valid request with current or past timestamp (offline sync).
    /// </summary>
    [Fact]
    public void Validator_Should_NotHaveErrors_When_RequestIsValid()
    {
        // Arrange
        var request = new CreateTimeAnchorRequest(
            Id: Guid.NewGuid(),
            TeamId: Guid.NewGuid(),
            PeriodNumber: 1,
            Type: TimeAnchorType.PeriodStart,
            Timestamp: DateTime.UtcNow.AddHours(-2)
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="CreateTimeAnchorRequest.Id"/> is empty.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_IdIsEmpty()
    {
        // Arrange
        var request = new CreateTimeAnchorRequest(
            Id: Guid.Empty,
            TeamId: Guid.NewGuid(),
            PeriodNumber: 1,
            Type: TimeAnchorType.PeriodStart,
            Timestamp: DateTime.UtcNow
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.Id)
            .WithErrorMessage("Time anchor ID is required.");
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="CreateTimeAnchorRequest.TeamId"/> is empty.
    /// </summary>
    [Fact]
    public void Validator_ShouldHaveError_WhenTeamIdIsEmpty()
    {
        // Arrange
        var request = new CreateTimeAnchorRequest(
            Id: Guid.NewGuid(),
            TeamId: Guid.Empty,
            PeriodNumber: 1,
            Type: TimeAnchorType.PeriodStart,
            Timestamp: DateTime.UtcNow
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.TeamId)
            .WithErrorMessage("Team ID is required.");
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="CreateTimeAnchorRequest.PeriodNumber"/> is zero or negative.
    /// </summary>
    /// <param name="invalidPeriod">The invalid period number value to test.</param>
    [Theory]
    [InlineData(0)]
    [InlineData(-1)]
    public void Validator_Should_HaveError_When_PeriodNumberIsInvalid(int invalidPeriod)
    {
        // Arrange
        var request = new CreateTimeAnchorRequest(
            Id: Guid.NewGuid(),
            TeamId: Guid.NewGuid(),
            PeriodNumber: invalidPeriod,
            Type: TimeAnchorType.PeriodStart,
            Timestamp: DateTime.UtcNow
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.PeriodNumber)
            .WithErrorMessage("Period number must be greater than zero.");
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="CreateTimeAnchorRequest.Type"/> contains an invalid enum value.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_TypeIsInvalid()
    {
        // Arrange
        var request = new CreateTimeAnchorRequest(
            Id: Guid.NewGuid(),
            TeamId: Guid.NewGuid(),
            PeriodNumber: 1,
            Type: (TimeAnchorType)999,
            Timestamp: DateTime.UtcNow
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.Type)
            .WithErrorMessage("Invalid time anchor type provided.");
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="CreateTimeAnchorRequest.Timestamp"/> is default/empty.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_TimestampIsDefault()
    {
        // Arrange
        var request = new CreateTimeAnchorRequest(
            Id: Guid.NewGuid(),
            TeamId: Guid.NewGuid(),
            PeriodNumber: 1,
            Type: TimeAnchorType.PeriodStart,
            Timestamp: default
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.Timestamp)
            .WithErrorMessage("Timestamp is required.");
    }

    /// <summary>
    /// Verifies that an error is returned when <see cref="CreateTimeAnchorRequest.Timestamp"/> is set too far in the future.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_TimestampIsInFuture()
    {
        // Arrange
        var request = new CreateTimeAnchorRequest(
            Id: Guid.NewGuid(),
            TeamId: Guid.NewGuid(),
            PeriodNumber: 1,
            Type: TimeAnchorType.PeriodStart,
            Timestamp: DateTime.UtcNow.AddMinutes(10)
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.Timestamp)
            .WithErrorMessage("Timestamp cannot be in the future.");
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
        var request = new CreateTimeAnchorRequest(Guid.NewGuid(), Guid.NewGuid(), 1, TimeAnchorType.PeriodStart, DateTime.UtcNow, invalidSeconds);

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
        var request = new CreateTimeAnchorRequest(Guid.NewGuid(), Guid.NewGuid(), 1, TimeAnchorType.PeriodStart, DateTime.UtcNow, validSeconds);

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }
}