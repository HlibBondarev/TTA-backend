using FluentValidation.TestHelper;
using TTA.BusinessLogic.Features.Matches.Queries;
using TTA.BusinessLogic.Features.Matches.Validators;

namespace TTA.BusinessLogic.Tests.Features.Matches.Validators;

/// <summary>
/// Unit tests for <see cref="GetMatchStudioSnapshotQueryValidator"/>.
/// </summary>
public class GetMatchStudioSnapshotQueryValidatorTests
{
    private readonly GetMatchStudioSnapshotQueryValidator _validator = new();

    /// <summary>
    /// Verifies that a query with a match identifier is valid.
    /// </summary>
    [Fact]
    public void Validate_ShouldNotHaveErrors_WhenMatchIdIsProvided()
    {
        // Act
        var result = _validator.TestValidate(new GetMatchStudioSnapshotQuery(Guid.NewGuid()));

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }

    /// <summary>
    /// Verifies that an empty match identifier is rejected.
    /// </summary>
    [Fact]
    public void Validate_ShouldHaveError_WhenMatchIdIsEmpty()
    {
        // Act
        var result = _validator.TestValidate(new GetMatchStudioSnapshotQuery(Guid.Empty));

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.MatchId).WithErrorMessage("Match ID is required.");
    }
}