using MediatR;
using TTA.BusinessLogic.Features.Teams.DTOs;

namespace TTA.BusinessLogic.Features.Teams.Queries;

/// <summary>
/// Query to retrieve the team catalog.
/// </summary>
/// <param name="SportId">An optional sport identifier to filter by; <c>null</c> returns teams of every sport.</param>
public record GetTeamsQuery(Guid? SportId = null) : IRequest<IEnumerable<TeamResponse>>;
