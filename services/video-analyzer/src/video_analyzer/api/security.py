"""Request authentication: the internal API key and the project-scoped media tokens."""

from __future__ import annotations

import hmac
from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import Header, HTTPException, Query, status

from video_analyzer.config import INTERNAL_API_KEY_HEADER
from video_analyzer.studio.media_tokens import StudioMediaTokens

ApiKeyHeader = Annotated[str | None, Header(alias=INTERNAL_API_KEY_HEADER)]
MediaTokenQuery = Annotated[
    str | None, Query(description="Media token of the project, instead of the API key header.")
]


def is_internal_api_key(candidate: str | None, internal_api_key: str) -> bool:
    """Compare a received key in constant time; the key may contain any characters."""
    if not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), internal_api_key.encode("utf-8"))


def build_api_key_guard(internal_api_key: str) -> Callable[..., None]:
    """Return a dependency that rejects requests without the internal API key."""

    def require_api_key(x_internal_api_key: ApiKeyHeader = None) -> None:
        if not is_internal_api_key(x_internal_api_key, internal_api_key):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Invalid or missing {INTERNAL_API_KEY_HEADER}.",
            )

    return require_api_key


def build_media_guard(
    internal_api_key: str, media_tokens: StudioMediaTokens
) -> Callable[..., None]:
    """Return a dependency for media URLs, which accepts the API key or a token of the project."""

    def require_media_access(
        project_id: UUID,
        x_internal_api_key: ApiKeyHeader = None,
        token: MediaTokenQuery = None,
    ) -> None:
        if is_internal_api_key(x_internal_api_key, internal_api_key):
            return
        if token is None or not media_tokens.verify(token, project_id):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"A valid {INTERNAL_API_KEY_HEADER} or media token is required.",
            )

    return require_media_access
