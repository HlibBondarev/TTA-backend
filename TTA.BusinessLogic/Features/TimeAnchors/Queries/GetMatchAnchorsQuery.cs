using MediatR;
using TTA.BusinessLogic.Features.TimeAnchors.DTOs;

namespace TTA.BusinessLogic.Features.TimeAnchors.Queries;

/// <summary>
/// Query to retrieve the time anchors associated with a specific match, optionally scoped to a single team perspective.
/// </summary>
/// <param name="MatchId">The unique identifier of the match.</param>
/// <param name="TeamId">
/// The optional identifier of the team perspective to filter by; when <c>null</c>, anchors of both teams are returned.
/// </param>
public record GetMatchAnchorsQuery(Guid MatchId, Guid? TeamId = null) : IRequest<IEnumerable<TimeAnchorResponse>>;