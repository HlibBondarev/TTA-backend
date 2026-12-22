using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Authorization.Infrastructure;
using System.Security.Claims;
using TTA.BusinessLogic.Services.Api;
using TTA.Common.Enums;

namespace TTA.WebAPI.Authorization;

/// <summary>
/// Evaluates <see cref="StudioSnapshotAccessRequirement"/> for internal service callers and Global Admins.
/// </summary>
/// <remarks>
/// A request that carries the <see cref="InternalApiKeyConstants.HeaderName"/> header is judged by that key alone:
/// an invalid, blank or unverifiable key is rejected even when the caller is also a Global Admin.
/// Requests without the header are judged by the user authenticated with the default scheme.
/// </remarks>
/// <param name="accessService">The service that resolves the access policies of a user.</param>
/// <param name="logger">The logger instance for diagnostic messages.</param>
public sealed class StudioSnapshotAccessHandler(
    IAccessService accessService,
    ILogger<StudioSnapshotAccessHandler> logger)
    : AuthorizationHandler<StudioSnapshotAccessRequirement>
{
    private const string SubjectClaimType = "sub";

    /// <summary>
    /// Grants the requirement to a valid internal service caller or a Global Admin. Unexpected errors deny access.
    /// </summary>
    /// <param name="context">The authorization context containing the user and the HTTP context resource.</param>
    /// <param name="requirement">The requirement to evaluate.</param>
    /// <returns>A task representing the asynchronous evaluation process.</returns>
    protected override async Task HandleRequirementAsync(
        AuthorizationHandlerContext context,
        StudioSnapshotAccessRequirement requirement)
    {
        if (context.Resource is not HttpContext httpContext)
        {
            return;
        }

        try
        {
            if (httpContext.Request.Headers.ContainsKey(InternalApiKeyConstants.HeaderName))
            {
                await AuthorizeInternalServiceAsync(context, requirement, httpContext);
                return;
            }

            await AuthorizeGlobalAdminAsync(context, requirement, httpContext.RequestAborted);
        }
        catch (OperationCanceledException ex) when (httpContext.RequestAborted.IsCancellationRequested)
        {
            logger.LogDebug(ex, "Studio snapshot authorization stopped: the request was aborted.");
        }
        catch (Exception ex)
        {
            logger.LogError(ex, "Studio snapshot authorization failed unexpectedly; access is denied.");
        }
    }

    private async Task AuthorizeInternalServiceAsync(
        AuthorizationHandlerContext context,
        StudioSnapshotAccessRequirement requirement,
        HttpContext httpContext)
    {
        var result = await httpContext.AuthenticateAsync(InternalApiKeyConstants.SchemeName);
        if (!result.Succeeded)
        {
            logger.LogWarning("Studio snapshot access denied: the presented internal API key was rejected.");
            return;
        }

        if (context.User.Identity?.IsAuthenticated != true)
        {
            httpContext.User = result.Principal;
        }

        context.Succeed(requirement);
        SatisfyAuthenticatedUserRequirements(context);
    }

    private async Task AuthorizeGlobalAdminAsync(
        AuthorizationHandlerContext context,
        StudioSnapshotAccessRequirement requirement,
        CancellationToken cancellationToken)
    {
        if (context.User.Identity?.IsAuthenticated != true)
        {
            return;
        }

        var userId = context.User.FindFirst(ClaimTypes.NameIdentifier)?.Value
                     ?? context.User.FindFirst(SubjectClaimType)?.Value;

        if (string.IsNullOrEmpty(userId))
        {
            logger.LogWarning("Studio snapshot access denied: the user identifier claim is missing.");
            return;
        }

        if (await accessService.HasAccessAsync(userId, AppRole.FullControl, TargetScope.Global, null, cancellationToken))
        {
            context.Succeed(requirement);
        }
    }

    /// <summary>
    /// Satisfies the "authenticated user" requirement that the controller-level <c>[Authorize]</c> attribute adds to the policy.
    /// It is evaluated against the principal of the default scheme, which stays anonymous for a caller that is authenticated
    /// by the internal API key only.
    /// </summary>
    private static void SatisfyAuthenticatedUserRequirements(AuthorizationHandlerContext context)
    {
        foreach (var pending in context.PendingRequirements.OfType<DenyAnonymousAuthorizationRequirement>().ToList())
        {
            context.Succeed(pending);
        }
    }
}