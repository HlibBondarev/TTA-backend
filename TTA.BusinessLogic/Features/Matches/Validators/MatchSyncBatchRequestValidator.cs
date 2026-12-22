using FluentValidation;
using TTA.BusinessLogic.Features.Matches.DTOs;

namespace TTA.BusinessLogic.Features.Matches.Validators;

/// <summary>
/// Validator for the <see cref="MatchSyncBatchRequest"/> payload.
/// Reuses individual item validators for nested collections.
/// </summary>
public class MatchSyncBatchRequestValidator : AbstractValidator<MatchSyncBatchRequest>
{
    /// <summary>
    /// Initializes validation rules for <see cref="MatchSyncBatchRequest"/>.
    /// </summary>
    public MatchSyncBatchRequestValidator()
    {
        this.AddTimelineRules(x => x.Events, x => x.Anchors, x => x.Presences);
    }
}