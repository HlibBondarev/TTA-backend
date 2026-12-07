using TTA.DataAccess.Models;

namespace TTA.BusinessLogic.Features.Teams.DTOs;

/// <summary>
/// Extensions to map a <see cref="Team"/> domain model to a <see cref="TeamResponse"/> DTO.
/// </summary>
public static class TeamMappingExtensions
{
    /// <summary>
    /// Converts a <see cref="Team"/> domain model to a <see cref="TeamResponse"/>.
    /// </summary>
    /// <param name="model">The team domain model to convert.</param>
    /// <returns>The mapped <see cref="TeamResponse"/>.</returns>
    public static TeamResponse ToResponse(this Team model) =>
        new(model.Id, model.ClubId, model.SportId, model.Name,
            model.MinBirthYear, (int)model.Gender, model.CreatedAt);
}
