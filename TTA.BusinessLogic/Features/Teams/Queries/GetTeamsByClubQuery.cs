using MediatR;
using TTA.BusinessLogic.Features.Teams.DTOs;

namespace TTA.BusinessLogic.Features.Teams.Queries;

/// <summary>
/// Query to retrieve the teams of a specific club.
/// </summary>
/// <param name="ClubId">The unique identifier of the club.</param>
public record GetTeamsByClubQuery(Guid ClubId) : IRequest<IEnumerable<TeamResponse>>;
