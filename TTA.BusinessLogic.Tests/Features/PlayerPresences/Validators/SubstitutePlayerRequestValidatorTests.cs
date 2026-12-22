using FluentValidation.TestHelper;
using TTA.BusinessLogic.Features.PlayerPresences.DTOs;
using TTA.BusinessLogic.Features.PlayerPresences.Validators;

namespace TTA.BusinessLogic.Tests.Features.PlayerPresences.Validators;

/// <summary>
/// Unit tests for the <see cref="SubstitutePlayerRequestValidator"/> class.
/// Validates business rules for incoming player substitution requests.
/// </summary>
public class SubstitutePlayerRequestValidatorTests
{
    private readonly SubstitutePlayerRequestValidator _validator;

    /// <summary>
    /// Initializes a new instance of the <see cref="SubstitutePlayerRequestValidatorTests"/> class.
    /// </summary>
    public SubstitutePlayerRequestValidatorTests()
    {
        _validator = new SubstitutePlayerRequestValidator();
    }

    /// <summary>
    /// Verifies that the validator does not return any errors for a perfectly valid request payload.
    /// </summary>
    [Fact]
    public void Validator_Should_NotHaveErrors_When_RequestIsValid()
    {
        // Arrange
        var request = new SubstitutePlayerRequest(
            PeriodNumber: 1,
            PlayerOutLineupId: Guid.NewGuid(),
            PlayerInLineupId: Guid.NewGuid(),
            IncomingPresenceId: Guid.NewGuid(),
            SubstitutionTime: DateTime.UtcNow
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }

    /// <summary>
    /// Verifies that a validation error is generated when <see cref="SubstitutePlayerRequest.PeriodNumber"/> is zero or negative.
    /// </summary>
    /// <param name="invalidPeriod">The invalid period sequence number supplied by the InlineData attribute.</param>
    [Theory]
    [InlineData(0)]
    [InlineData(-1)]
    public void Validator_Should_HaveError_When_PeriodNumberIsInvalid(int invalidPeriod)
    {
        // Arrange
        var request = new SubstitutePlayerRequest(
            PeriodNumber: invalidPeriod,
            PlayerOutLineupId: Guid.NewGuid(),
            PlayerInLineupId: Guid.NewGuid(),
            IncomingPresenceId: Guid.NewGuid(),
            SubstitutionTime: DateTime.UtcNow
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.PeriodNumber)
            .WithErrorMessage("Period number must be greater than zero.");
    }

    /// <summary>
    /// Verifies that a validation error is generated when <see cref="SubstitutePlayerRequest.PlayerOutLineupId"/> is an empty globally unique identifier.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_PlayerOutLineupIdIsEmpty()
    {
        // Arrange
        var request = new SubstitutePlayerRequest(
            PeriodNumber: 1,
            PlayerOutLineupId: Guid.Empty,
            PlayerInLineupId: Guid.NewGuid(),
            IncomingPresenceId: Guid.NewGuid(),
            SubstitutionTime: DateTime.UtcNow
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.PlayerOutLineupId)
            .WithErrorMessage("Outgoing player lineup identifier is required.");
    }

    /// <summary>
    /// Verifies that a validation error is generated when <see cref="SubstitutePlayerRequest.PlayerInLineupId"/> is an empty globally unique identifier.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_PlayerInLineupIdIsEmpty()
    {
        // Arrange
        var request = new SubstitutePlayerRequest(
            PeriodNumber: 1,
            PlayerOutLineupId: Guid.NewGuid(),
            PlayerInLineupId: Guid.Empty,
            IncomingPresenceId: Guid.NewGuid(),
            SubstitutionTime: DateTime.UtcNow
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.PlayerInLineupId)
            .WithErrorMessage("Incoming player lineup identifier is required.");
    }

    /// <summary>
    /// Verifies that a validation error is generated when the incoming and outgoing player identifiers are exactly identical.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_IncomingAndOutgoingPlayersAreTheSame()
    {
        // Arrange
        var samePlayerId = Guid.NewGuid();

        var request = new SubstitutePlayerRequest(
            PeriodNumber: 1,
            PlayerOutLineupId: samePlayerId,
            PlayerInLineupId: samePlayerId,
            IncomingPresenceId: Guid.NewGuid(),
            SubstitutionTime: DateTime.UtcNow
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.PlayerInLineupId)
            .WithErrorMessage("Incoming and outgoing players must be different.");
    }

    /// <summary>
    /// Verifies that a validation error is generated when <see cref="SubstitutePlayerRequest.IncomingPresenceId"/> is an empty globally unique identifier.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_IncomingPresenceIdIsEmpty()
    {
        // Arrange
        var request = new SubstitutePlayerRequest(
            PeriodNumber: 1,
            PlayerOutLineupId: Guid.NewGuid(),
            PlayerInLineupId: Guid.NewGuid(),
            IncomingPresenceId: Guid.Empty,
            SubstitutionTime: DateTime.UtcNow
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.IncomingPresenceId)
            .WithErrorMessage("Incoming player presence identifier is required.");
    }

    /// <summary>
    /// Verifies that a validation error is generated when <see cref="SubstitutePlayerRequest.SubstitutionTime"/> is a default timestamp value.
    /// </summary>
    [Fact]
    public void Validator_Should_HaveError_When_SubstitutionTimeIsDefault()
    {
        // Arrange
        var request = new SubstitutePlayerRequest(
            PeriodNumber: 1,
            PlayerOutLineupId: Guid.NewGuid(),
            PlayerInLineupId: Guid.NewGuid(),
            IncomingPresenceId: Guid.NewGuid(),
            SubstitutionTime: default
        );

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.SubstitutionTime)
            .WithErrorMessage("Substitution timestamp is required.");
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
    public void Validator_Should_HaveError_When_SubstitutionVideoSecIsInvalid(double invalidSeconds)
    {
        // Arrange
        var request = new SubstitutePlayerRequest(1, Guid.NewGuid(), Guid.NewGuid(), Guid.NewGuid(), DateTime.UtcNow, invalidSeconds);

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.SubstitutionVideoSec)
            .WithErrorMessage("SubstitutionVideoSec must be a finite non-negative number of seconds.");
    }

    /// <summary>
    /// Verifies that omitted, zero and positive video timecodes are accepted.
    /// </summary>
    /// <param name="validSeconds">The valid video timecode.</param>
    [Theory]
    [InlineData(null)]
    [InlineData(0d)]
    [InlineData(5400.125)]
    public void Validator_Should_NotHaveError_When_SubstitutionVideoSecIsValidOrOmitted(double? validSeconds)
    {
        // Arrange
        var request = new SubstitutePlayerRequest(1, Guid.NewGuid(), Guid.NewGuid(), Guid.NewGuid(), DateTime.UtcNow, validSeconds);

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }
}