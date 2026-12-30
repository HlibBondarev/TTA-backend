using System.Text.Json;
using System.Text.Json.Serialization;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;

namespace TTA.DataAccess.Tests.Enums;

/// <summary>
/// Unit tests for the <see cref="PossessionChange"/> enum and its default usage on <see cref="EventDefinition"/>.
/// </summary>
public class PossessionChangeTests
{
    private static readonly JsonSerializerOptions StringEnumJsonOptions = new()
    {
        Converters = { new JsonStringEnumConverter() }
    };

    [Fact]
    public void PossessionChange_HasThreeMembers()
    {
        var values = Enum.GetValues<PossessionChange>();
        Assert.Equal(3, values.Length);
    }

    [Theory]
    [InlineData(PossessionChange.None, 0)]
    [InlineData(PossessionChange.Gained, 1)]
    [InlineData(PossessionChange.Lost, 2)]
    public void PossessionChange_Members_HaveExpectedIntegerValues(PossessionChange change, int expectedValue)
    {
        Assert.Equal(expectedValue, (int)change);
    }

    [Fact]
    public void PossessionChange_DefaultValue_IsNone()
    {
        Assert.Equal(PossessionChange.None, default(PossessionChange));
    }

    [Fact]
    public void EventDefinition_PossessionChange_DefaultsToNone()
    {
        var definition = new EventDefinition();

        Assert.Equal(PossessionChange.None, definition.PossessionChange);
    }

    [Theory]
    [InlineData(PossessionChange.None, "\"None\"")]
    [InlineData(PossessionChange.Gained, "\"Gained\"")]
    [InlineData(PossessionChange.Lost, "\"Lost\"")]
    public void PossessionChange_RoundTripsAsString_WhenJsonStringEnumConverterIsRegistered(
        PossessionChange change, string expectedJson)
    {
        var json = JsonSerializer.Serialize(change, StringEnumJsonOptions);
        var restored = JsonSerializer.Deserialize<PossessionChange>(json, StringEnumJsonOptions);

        Assert.Equal(expectedJson, json);
        Assert.Equal(change, restored);
    }

    [Theory]
    [InlineData(-1)]
    [InlineData(3)]
    [InlineData(99)]
    public void PossessionChange_UndefinedValue_IsNotDefined(int value)
    {
        Assert.False(Enum.IsDefined(typeof(PossessionChange), value));
    }
}
