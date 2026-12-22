using FluentValidation;
using System.Linq.Expressions;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.GameEvents.Validators;
using TTA.BusinessLogic.Features.PlayerPresences.DTOs;
using TTA.BusinessLogic.Features.PlayerPresences.Validators;
using TTA.BusinessLogic.Features.TimeAnchors.DTOs;
using TTA.BusinessLogic.Features.TimeAnchors.Validators;

namespace TTA.BusinessLogic.Features.Matches.Validators;

/// <summary>
/// Validation rules shared by the requests that carry a batch of match timeline entities.
/// </summary>
internal static class MatchTimelineValidationExtensions
{
    /// <summary>
    /// Requires the event, anchor and presence collections to be present and validates each of their items with the item validators.
    /// </summary>
    /// <typeparam name="T">The type of the validated request.</typeparam>
    /// <param name="validator">The validator the rules are added to.</param>
    /// <param name="events">Selects the game events of the request.</param>
    /// <param name="anchors">Selects the time anchors of the request.</param>
    /// <param name="presences">Selects the player presences of the request.</param>
    public static void AddTimelineRules<T>(
        this AbstractValidator<T> validator,
        Expression<Func<T, IEnumerable<CreateGameEventRequest>>> events,
        Expression<Func<T, IEnumerable<CreateTimeAnchorRequest>>> anchors,
        Expression<Func<T, IEnumerable<CreatePlayerPresenceRequest>>> presences)
    {
        validator.RuleFor(events)
            .NotNull().WithMessage("Events collection cannot be null.");

        validator.RuleFor(anchors)
            .NotNull().WithMessage("Anchors collection cannot be null.");

        validator.RuleFor(presences)
            .NotNull().WithMessage("Presences collection cannot be null.");

        validator.RuleForEach(events)
            .NotNull()
            .SetValidator(new CreateGameEventRequestValidator());

        validator.RuleForEach(anchors)
            .NotNull()
            .SetValidator(new CreateTimeAnchorRequestValidator());

        validator.RuleForEach(presences)
            .NotNull()
            .SetValidator(new CreatePlayerPresenceRequestValidator());
    }
}