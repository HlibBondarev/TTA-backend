using FluentAssertions;
using TTA.WebAPI.Authorization;

namespace TTA.WebAPI.Tests.Authorization;

/// <summary>
/// Unit tests for <see cref="InternalApiKeyOptions"/>.
/// </summary>
public class InternalApiKeyOptionsTests
{
    /// <summary>
    /// Verifies that missing, blank and placeholder keys are treated as unconfigured.
    /// </summary>
    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData("   ")]
    [InlineData("changeme")]
    [InlineData("CHANGE-ME")]
    [InlineData(" replace-me ")]
    [InlineData("your-internal-api-key")]
    [InlineData("<internal-api-key>")]
    public void HasUsableKey_ShouldReturnFalse_WhenKeyIsMissingBlankOrPlaceholder(string? apiKey)
    {
        // Arrange
        var options = new InternalApiKeyOptions { ApiKey = apiKey };

        // Act & Assert
        options.HasUsableKey().Should().BeFalse();
    }

    /// <summary>
    /// Verifies that a real key is treated as configured.
    /// </summary>
    [Fact]
    public void HasUsableKey_ShouldReturnTrue_WhenKeyIsSet()
    {
        // Arrange
        var options = new InternalApiKeyOptions { ApiKey = "a-real-random-secret" };

        // Act & Assert
        options.HasUsableKey().Should().BeTrue();
    }
}
