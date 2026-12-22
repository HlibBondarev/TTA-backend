using MediatR;
using TTA.BusinessLogic.Features.Matches.DTOs;

namespace TTA.BusinessLogic.Features.Matches.Commands;

/// <summary>
/// Command to atomically publish the reviewed match studio timeline of one or both teams.
/// </summary>
/// <param name="MatchId">The unique identifier of the match.</param>
/// <param name="Request">The published teams, their timeline and the optional match metadata.</param>
public record PublishMatchStudioCommand(
    Guid MatchId,
    PublishMatchStudioRequest Request) : IRequest<PublishMatchStudioResponse>;