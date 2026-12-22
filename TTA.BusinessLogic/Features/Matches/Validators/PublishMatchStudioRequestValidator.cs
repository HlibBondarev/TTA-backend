using FluentValidation;
using TTA.BusinessLogic.Features.Matches.DTOs;

namespace TTA.BusinessLogic.Features.Matches.Validators;

/// <summary>
/// Validator for the <see cref="PublishMatchStudioRequest"/> payload.
/// Validates the published teams and match metadata, and reuses the individual item validators for the timeline collections.
/// </summary>
public class PublishMatchStudioRequestValidator : AbstractValidator<PublishMatchStudioRequest>
{
    private const int MinPublishedTeams = 1;
    private const int MaxPublishedTeams = 2;
    private const double MinTemperature = -50;
    private const double MaxTemperature = 60;
    private const int ReviewVideoUrlMaxLength = RecordMatchResultRequestValidator.ReviewVideoUrlMaxLength;
    private const string ScorePairMessage = "Home and guest scores must be provided together.";

    /// <summary>
    /// Initializes validation rules for <see cref="PublishMatchStudioRequest"/>.
    /// </summary>
    public PublishMatchStudioRequestValidator()
    {
        AddTeamRules();
        AddScoreRules();

        RuleFor(x => x.Temperature)
            .InclusiveBetween(MinTemperature, MaxTemperature)
            .WithMessage($"Temperature must be between {MinTemperature} and {MaxTemperature} degrees Celsius.")
            .When(x => x.Temperature.HasValue);

        RuleFor(x => x.ReviewVideoUrl)
            .NotEmpty().WithMessage("Review video URL cannot be empty or whitespace.")
            .MaximumLength(ReviewVideoUrlMaxLength).WithMessage($"Review video URL cannot exceed {ReviewVideoUrlMaxLength} characters.")
            .When(x => x.ReviewVideoUrl is not null);

        this.AddTimelineRules(x => x.Events, x => x.Anchors, x => x.Presences);
    }

    private void AddTeamRules()
    {
        RuleFor(x => x.TeamIds)
            .Cascade(CascadeMode.Stop)
            .NotNull().WithMessage("Team IDs collection cannot be null.")
            .Must(ids => ids.Count is >= MinPublishedTeams and <= MaxPublishedTeams)
            .WithMessage($"Between {MinPublishedTeams} and {MaxPublishedTeams} teams must be published.")
            .Must(ids => ids.Distinct().Count() == ids.Count)
            .WithMessage("Team IDs must be unique.");

        RuleForEach(x => x.TeamIds)
            .NotEmpty().WithMessage("Team ID cannot be an empty GUID.");
    }

    private void AddScoreRules()
    {
        RuleFor(x => x.HomeScore)
            .GreaterThanOrEqualTo(0).WithMessage("Home score cannot be negative.");

        RuleFor(x => x.GuestScore)
            .GreaterThanOrEqualTo(0).WithMessage("Guest score cannot be negative.");

        RuleFor(x => x.HomeScore)
            .NotNull().WithMessage(ScorePairMessage)
            .When(x => x.GuestScore.HasValue);

        RuleFor(x => x.GuestScore)
            .NotNull().WithMessage(ScorePairMessage)
            .When(x => x.HomeScore.HasValue);
    }
}