using MediatR;
using TTA.BusinessLogic.Features.Teams.DTOs;

namespace TTA.BusinessLogic.Features.Tournaments.Queries;

/// <summary>
/// Query to retrieve the teams registered in the player rosters of a tournament.
/// </summary>
/// <param name="TournamentId">The unique identifier of the tournament.</param>
public record GetTournamentTeamsQuery(Guid TournamentId) : IRequest<IEnumerable<TeamResponse>>;
