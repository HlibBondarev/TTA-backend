using MediatR;
using TTA.BusinessLogic.Features.Clubs.DTOs;

namespace TTA.BusinessLogic.Features.Clubs.Queries;

/// <summary>
/// Query to retrieve the club catalog.
/// </summary>
public record GetClubsQuery : IRequest<IEnumerable<ClubResponse>>;
