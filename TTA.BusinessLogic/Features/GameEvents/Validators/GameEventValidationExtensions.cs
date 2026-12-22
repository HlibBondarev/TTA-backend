using FluentValidation;

namespace TTA.BusinessLogic.Features.GameEvents.Validators;

/// <summary>
/// Reusable validation rules for game event coordinate and clean time properties.
/// </summary>
public static class GameEventValidationExtensions
{
    /// <summary>
    /// Exclusive upper bound of a period-scoped clean time. Longer values are rejected because their day component
    /// cannot be represented unambiguously in the interval payload sent to PostgreSQL.
    /// </summary>
    private static readonly TimeSpan NormalizedMatchTimeUpperBound = TimeSpan.FromDays(1);

    /// <summary>
    /// Configures range (0.00 - 100.00) and precision (max 2 decimal places) validation rules for coordinate values.
    /// </summary>
    public static IRuleBuilderOptions<T, decimal?> ValidCoordinate<T>(
        this IRuleBuilder<T, decimal?> ruleBuilder,
        string propertyName)
    {
        return ruleBuilder
            .InclusiveBetween(0.00m, 100.00m)
            .WithMessage($"{propertyName} must be between 0.00 and 100.00.")
            .PrecisionScale(5, 2, ignoreTrailingZeros: true)
            .WithMessage($"{propertyName} cannot have more than 2 decimal places.");
    }

    /// <summary>
    /// Requires an optional period-scoped clean time to be non-negative and shorter than 24 hours. A <c>null</c> value is valid.
    /// </summary>
    /// <typeparam name="T">The type of the validated request.</typeparam>
    /// <param name="ruleBuilder">The rule builder of the clean time property.</param>
    /// <returns>The rule builder options for further configuration.</returns>
    public static IRuleBuilderOptions<T, TimeSpan?> ValidNormalizedMatchTime<T>(this IRuleBuilder<T, TimeSpan?> ruleBuilder)
    {
        return ruleBuilder
            .GreaterThanOrEqualTo(TimeSpan.Zero)
            .WithMessage("NormalizedMatchTime cannot be negative.")
            .LessThan(NormalizedMatchTimeUpperBound)
            .WithMessage("NormalizedMatchTime must be shorter than 24 hours.");
    }

    /// <summary>
    /// Requires the clean time to be provided whenever the request locks it.
    /// </summary>
    /// <typeparam name="T">The type of the validated request.</typeparam>
    /// <param name="ruleBuilder">The rule builder of the clean time property.</param>
    /// <param name="isLocked">Determines whether the request locks the clean time.</param>
    /// <returns>The rule builder options for further configuration.</returns>
    public static IRuleBuilderOptions<T, TimeSpan?> RequiredWhenLocked<T>(
        this IRuleBuilder<T, TimeSpan?> ruleBuilder,
        Func<T, bool> isLocked)
    {
        return ruleBuilder
            .NotNull()
            .When(isLocked)
            .WithMessage("NormalizedMatchTime is required when IsNormalizedTimeLocked is true.");
    }
}