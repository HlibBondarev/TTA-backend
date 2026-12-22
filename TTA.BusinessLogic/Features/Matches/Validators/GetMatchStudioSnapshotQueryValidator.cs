using FluentValidation;
using TTA.BusinessLogic.Features.Matches.Queries;

namespace TTA.BusinessLogic.Features.Matches.Validators;

/// <summary>
/// Validator for <see cref="GetMatchStudioSnapshotQuery"/>.
/// Ensures that the match identifier is provided.
/// </summary>
public class GetMatchStudioSnapshotQueryValidator : AbstractValidator<GetMatchStudioSnapshotQuery>
{
    /// <summary>
    /// Initializes validation rules for match studio snapshot queries.
    /// </summary>
    public GetMatchStudioSnapshotQueryValidator()
    {
        RuleFor(x => x.MatchId)
            .NotEmpty()
            .WithMessage("Match ID is required.");
    }
}