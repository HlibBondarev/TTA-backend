using MediatR;
using TTA.BusinessLogic.Features.Tournaments.DTOs;

namespace TTA.BusinessLogic.Features.Tournaments.Queries;

/// <summary>
/// Query to retrieve the tournament catalog.
/// </summary>
/// <param name="SportId">An optional sport identifier to filter by; <c>null</c> returns tournaments of every sport.</param>
/// <param name="IncludeJit">Whether JIT Quick Match tournaments are included; <c>false</c> by default.</param>
public record GetTournamentsQuery(Guid? SportId = null, bool IncludeJit = false)
    : IRequest<IEnumerable<TournamentResponse>>;
