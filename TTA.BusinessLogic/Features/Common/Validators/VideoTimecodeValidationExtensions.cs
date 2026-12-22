using FluentValidation;

namespace TTA.BusinessLogic.Features.Common.Validators;

/// <summary>
/// Reusable validation rules for optional offsets (in seconds) on the match review video.
/// </summary>
public static class VideoTimecodeValidationExtensions
{
    /// <summary>
    /// Requires an optional video timecode to be a finite, non-negative number of seconds. A <c>null</c> timecode is valid.
    /// </summary>
    /// <typeparam name="T">The type of the validated request.</typeparam>
    /// <param name="ruleBuilder">The rule builder of the timecode property.</param>
    /// <param name="propertyName">The property name used in the validation message.</param>
    /// <returns>The rule builder options for further configuration.</returns>
    public static IRuleBuilderOptions<T, double?> ValidVideoTimecode<T>(
        this IRuleBuilder<T, double?> ruleBuilder,
        string propertyName)
    {
        return ruleBuilder
            .Must(IsFiniteAndNonNegative)
            .WithMessage($"{propertyName} must be a finite non-negative number of seconds.");
    }

    private static bool IsFiniteAndNonNegative(double? seconds)
        => seconds is not { } value || (double.IsFinite(value) && value >= 0);
}
