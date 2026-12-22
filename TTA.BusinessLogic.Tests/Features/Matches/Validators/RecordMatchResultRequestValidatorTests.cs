using FluentValidation.TestHelper;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.Matches.Validators;

namespace TTA.BusinessLogic.Tests.Features.Matches.Validators;

/// <summary>
/// Unit tests for <see cref="RecordMatchResultRequestValidator"/> to ensure 
/// match scores and weather data are within valid ranges.
/// </summary>
public class RecordMatchResultRequestValidatorTests
{
    private readonly RecordMatchResultRequestValidator _validator = new();

    /// <summary>
    /// Verifies that a valid result request (with or without temperature) is accepted.
    /// </summary>
    [Theory]
    [InlineData(0, 0, 20.0)]
    [InlineData(5, 3, null)]
    public void Should_Not_Have_Error_When_Result_Is_Valid(int homeScore, int guestScore, double? temp)
    {
        // Arrange
        var request = new RecordMatchResultRequest(homeScore, guestScore, temp);

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }

    /// <summary>
    /// Verifies that negative scores are rejected.
    /// </summary>
    [Theory]
    [InlineData(-1, 0)]
    [InlineData(0, -5)]
    public void Should_Have_Error_When_Scores_Are_Negative(int homeScore, int guestScore)
    {
        // Arrange
        var request = new RecordMatchResultRequest(homeScore, guestScore, 20.0);

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        if (homeScore < 0) result.ShouldHaveValidationErrorFor(x => x.HomeScore);
        if (guestScore < 0) result.ShouldHaveValidationErrorFor(x => x.GuestScore);
    }

    /// <summary>
    /// Verifies that extreme temperature values outside the defined range trigger errors.
    /// </summary>
    [Theory]
    [InlineData(-51)]
    [InlineData(61)]
    public void Should_Have_Error_When_Temperature_Is_Out_Of_Range(double invalidTemp)
    {
        // Arrange
        var request = new RecordMatchResultRequest(1, 1, invalidTemp);

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.Temperature)
            .WithErrorMessage("Temperature must be between -50 and 60 degrees Celsius.");
    }

    /// <summary>
    /// Verifies that an empty or whitespace review video location is rejected.
    /// </summary>
    /// <param name="invalidUrl">The invalid location.</param>
    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    public void Should_Have_Error_When_ReviewVideoUrl_Is_Blank(string invalidUrl)
    {
        // Arrange
        var request = new RecordMatchResultRequest(1, 1, null, invalidUrl);

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.ReviewVideoUrl)
            .WithErrorMessage("Review video URL cannot be empty or whitespace.");
    }

    /// <summary>
    /// Verifies the boundary of the maximum review video location length.
    /// </summary>
    /// <param name="length">The length of the location.</param>
    /// <param name="isValid">Whether the location is expected to be accepted.</param>
    [Theory]
    [InlineData(2048, true)]
    [InlineData(2049, false)]
    public void Should_Limit_ReviewVideoUrl_Length(int length, bool isValid)
    {
        // Arrange
        var request = new RecordMatchResultRequest(1, 1, null, new string('a', length));

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        if (isValid)
        {
            result.ShouldNotHaveValidationErrorFor(x => x.ReviewVideoUrl);
        }
        else
        {
            result.ShouldHaveValidationErrorFor(x => x.ReviewVideoUrl)
                .WithErrorMessage("Review video URL cannot exceed 2048 characters.");
        }
    }
}