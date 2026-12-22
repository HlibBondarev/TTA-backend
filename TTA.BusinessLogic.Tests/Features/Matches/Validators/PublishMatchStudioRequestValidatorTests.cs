using FluentValidation.TestHelper;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.Matches.Validators;
using TTA.BusinessLogic.Features.PlayerPresences.DTOs;
using TTA.BusinessLogic.Features.TimeAnchors.DTOs;
using TTA.DataAccess.Enums;

namespace TTA.BusinessLogic.Tests.Features.Matches.Validators;

/// <summary>
/// Unit tests for <see cref="PublishMatchStudioRequestValidator"/>.
/// </summary>
public class PublishMatchStudioRequestValidatorTests
{
    private const int ReviewVideoUrlMaxLength = 2048;

    private readonly PublishMatchStudioRequestValidator _validator = new();

    /// <summary>
    /// Verifies that a complete dual-team request is valid.
    /// </summary>
    [Fact]
    public void Validate_ShouldNotHaveErrors_WhenDualTeamRequestIsComplete()
    {
        // Arrange
        var request = new PublishMatchStudioRequest(
            [Guid.NewGuid(), Guid.NewGuid()], [CreateEvent()], [CreateAnchor()], [CreatePresence()],
            5, 4, 26.5, "https://video.example/studio.mp4");

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }

    /// <summary>
    /// Verifies that a single-team request with empty collections and without metadata is valid.
    /// </summary>
    [Fact]
    public void Validate_ShouldNotHaveErrors_WhenOnlyRequiredFieldsAreProvided()
    {
        // Act
        var result = _validator.TestValidate(CreateRequest());

        // Assert
        result.ShouldNotHaveAnyValidationErrors();
    }

    /// <summary>
    /// Verifies that a missing team collection is rejected.
    /// </summary>
    [Fact]
    public void Validate_ShouldHaveError_WhenTeamIdsIsNull()
    {
        // Act
        var result = _validator.TestValidate(CreateRequest() with { TeamIds = null! });

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.TeamIds).WithErrorMessage("Team IDs collection cannot be null.");
    }

    /// <summary>
    /// Verifies that the number of published teams is limited to the participants of a match.
    /// </summary>
    /// <param name="count">The number of published teams.</param>
    [Theory]
    [InlineData(0)]
    [InlineData(3)]
    public void Validate_ShouldHaveError_WhenTeamCountIsOutOfRange(int count)
    {
        // Arrange
        var request = CreateRequest() with { TeamIds = [.. Enumerable.Range(0, count).Select(_ => Guid.NewGuid())] };

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.TeamIds).WithErrorMessage("Between 1 and 2 teams must be published.");
    }

    /// <summary>
    /// Verifies that the same team cannot be published twice.
    /// </summary>
    [Fact]
    public void Validate_ShouldHaveError_WhenTeamIdsAreDuplicated()
    {
        // Arrange
        var teamId = Guid.NewGuid();

        // Act
        var result = _validator.TestValidate(CreateRequest() with { TeamIds = [teamId, teamId] });

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.TeamIds).WithErrorMessage("Team IDs must be unique.");
    }

    /// <summary>
    /// Verifies that an empty team identifier is rejected and reported with its position.
    /// </summary>
    [Fact]
    public void Validate_ShouldHaveError_WhenTeamIdIsEmpty()
    {
        // Act
        var result = _validator.TestValidate(CreateRequest() with { TeamIds = [Guid.NewGuid(), Guid.Empty] });

        // Assert
        result.ShouldHaveValidationErrorFor("TeamIds[1]").WithErrorMessage("Team ID cannot be an empty GUID.");
    }

    /// <summary>
    /// Verifies that scores are accepted only as a complete non-negative pair or not at all.
    /// </summary>
    /// <param name="homeScore">The home team score.</param>
    /// <param name="guestScore">The guest team score.</param>
    /// <param name="invalidProperty">The property expected to be reported, or <c>null</c> when the pair is valid.</param>
    [Theory]
    [InlineData(null, null, null)]
    [InlineData(0, 0, null)]
    [InlineData(12, 9, null)]
    [InlineData(5, null, nameof(PublishMatchStudioRequest.GuestScore))]
    [InlineData(null, 5, nameof(PublishMatchStudioRequest.HomeScore))]
    [InlineData(-1, 5, nameof(PublishMatchStudioRequest.HomeScore))]
    [InlineData(5, -1, nameof(PublishMatchStudioRequest.GuestScore))]
    public void Validate_ShouldRequireCompleteNonNegativeScorePair(int? homeScore, int? guestScore, string? invalidProperty)
    {
        // Act
        var result = _validator.TestValidate(CreateRequest() with { HomeScore = homeScore, GuestScore = guestScore });

        // Assert
        if (invalidProperty is null)
        {
            result.ShouldNotHaveAnyValidationErrors();
        }
        else
        {
            result.ShouldHaveValidationErrorFor(invalidProperty).Only();
        }
    }

    /// <summary>
    /// Verifies the inclusive temperature range.
    /// </summary>
    /// <param name="temperature">The recorded temperature.</param>
    /// <param name="isValid">Whether the temperature is expected to be valid.</param>
    [Theory]
    [InlineData(-50, true)]
    [InlineData(60, true)]
    [InlineData(-50.1, false)]
    [InlineData(60.1, false)]
    public void Validate_ShouldEnforceTemperatureRange(double temperature, bool isValid)
    {
        // Act
        var result = _validator.TestValidate(CreateRequest() with { Temperature = temperature });

        // Assert
        if (isValid)
        {
            result.ShouldNotHaveAnyValidationErrors();
        }
        else
        {
            result.ShouldHaveValidationErrorFor(x => x.Temperature)
                .WithErrorMessage("Temperature must be between -50 and 60 degrees Celsius.");
        }
    }

    /// <summary>
    /// Verifies that a supplied review video location must contain text.
    /// </summary>
    /// <param name="url">The review video location.</param>
    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    public void Validate_ShouldHaveError_WhenReviewVideoUrlIsBlank(string url)
    {
        // Act
        var result = _validator.TestValidate(CreateRequest() with { ReviewVideoUrl = url });

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.ReviewVideoUrl)
            .WithErrorMessage("Review video URL cannot be empty or whitespace.");
    }

    /// <summary>
    /// Verifies the maximum length of the review video location.
    /// </summary>
    [Fact]
    public void Validate_ShouldLimitReviewVideoUrlLength()
    {
        // Act
        var longest = _validator.TestValidate(CreateRequest() with { ReviewVideoUrl = new string('a', ReviewVideoUrlMaxLength) });
        var tooLong = _validator.TestValidate(CreateRequest() with { ReviewVideoUrl = new string('a', ReviewVideoUrlMaxLength + 1) });

        // Assert
        longest.ShouldNotHaveAnyValidationErrors();
        tooLong.ShouldHaveValidationErrorFor(x => x.ReviewVideoUrl);
    }

    /// <summary>
    /// Verifies that missing timeline collections are rejected.
    /// </summary>
    [Fact]
    public void Validate_ShouldHaveErrors_WhenTimelineCollectionsAreNull()
    {
        // Act
        var result = _validator.TestValidate(new PublishMatchStudioRequest([Guid.NewGuid()], null!, null!, null!));

        // Assert
        result.ShouldHaveValidationErrorFor(x => x.Events);
        result.ShouldHaveValidationErrorFor(x => x.Anchors);
        result.ShouldHaveValidationErrorFor(x => x.Presences);
    }

    /// <summary>
    /// Verifies that null timeline items are rejected.
    /// </summary>
    [Fact]
    public void Validate_ShouldHaveErrors_WhenTimelineItemsAreNull()
    {
        // Act
        var result = _validator.TestValidate(new PublishMatchStudioRequest([Guid.NewGuid()], [null!], [null!], [null!]));

        // Assert
        result.ShouldHaveValidationErrorFor("Events[0]");
        result.ShouldHaveValidationErrorFor("Anchors[0]");
        result.ShouldHaveValidationErrorFor("Presences[0]");
    }

    /// <summary>
    /// Verifies that every timeline item is validated by its own validator.
    /// </summary>
    [Fact]
    public void Validate_ShouldHaveErrors_WhenTimelineItemsAreInvalid()
    {
        // Arrange
        var request = CreateRequest() with
        {
            Events = [CreateEvent(), CreateEvent() with { IsNormalizedTimeLocked = true }],
            Anchors = [CreateAnchor() with { TeamId = Guid.Empty }],
            Presences = [CreatePresence() with { PeriodNumber = 0 }]
        };

        // Act
        var result = _validator.TestValidate(request);

        // Assert
        result.ShouldHaveValidationErrorFor("Events[1].NormalizedMatchTime");
        result.ShouldHaveValidationErrorFor("Anchors[0].TeamId");
        result.ShouldHaveValidationErrorFor("Presences[0].PeriodNumber");
    }

    private static PublishMatchStudioRequest CreateRequest() => new([Guid.NewGuid()], [], [], []);

    private static CreateGameEventRequest CreateEvent() =>
        new(Guid.NewGuid(), Guid.NewGuid(), Guid.NewGuid(), 1, DateTime.UtcNow, false);

    private static CreateTimeAnchorRequest CreateAnchor() =>
        new(Guid.NewGuid(), Guid.NewGuid(), 1, TimeAnchorType.PeriodStart, DateTime.UtcNow);

    private static CreatePlayerPresenceRequest CreatePresence() =>
        new(Guid.NewGuid(), Guid.NewGuid(), 1, DateTime.UtcNow, null);
}