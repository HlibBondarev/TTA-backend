using MediatR;
using TTA.BusinessLogic.Features.Matches.DTOs;

namespace TTA.BusinessLogic.Features.Matches.Queries;

/// <summary>
/// Query to retrieve the match studio snapshot covering both teams of a match.
/// </summary>
/// <param name="MatchId">The unique identifier of the match.</param>
public record GetMatchStudioSnapshotQuery(Guid MatchId) : IRequest<MatchStudioSnapshotResponse>;