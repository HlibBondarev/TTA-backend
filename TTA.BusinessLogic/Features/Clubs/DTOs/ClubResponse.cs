using TTA.DataAccess.Models;

namespace TTA.BusinessLogic.Features.Clubs.DTOs;

/// <summary>
/// Data transfer object representing a club for API responses.
/// </summary>
/// <param name="Id">The unique identifier of the club.</param>
/// <param name="CityId">The unique identifier of the city where the club is based.</param>
/// <param name="Name">The name of the club.</param>
/// <param name="CreatedAt">The timestamp when the club record was created.</param>
public record ClubResponse(Guid Id, Guid CityId, string Name, DateTime CreatedAt);

/// <summary>
/// Extensions to map a <see cref="Club"/> domain model to a <see cref="ClubResponse"/> DTO.
/// </summary>
public static class ClubMappingExtensions
{
    /// <summary>
    /// Converts a <see cref="Club"/> domain model to a <see cref="ClubResponse"/>.
    /// </summary>
    /// <param name="model">The club domain model to convert.</param>
    /// <returns>The mapped <see cref="ClubResponse"/>.</returns>
    public static ClubResponse ToResponse(this Club model) =>
        new(model.Id, model.CityId, model.Name, model.CreatedAt);
}
