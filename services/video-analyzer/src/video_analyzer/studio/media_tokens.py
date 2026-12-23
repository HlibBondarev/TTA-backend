"""Stateless project-scoped tokens for media URLs.

``<video src>`` and ``<img src>`` cannot send the internal API key header. A token in the URL
replaces it: an expiry time and an HMAC-SHA256 signature over the project id and that time. It
opens the media of one project for a limited time and never contains the API key itself.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import time
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from video_analyzer.schemas.draft import CamelCaseModel

_SEPARATOR = "."
# Signed along with the data, so signatures of this key for other purposes never fit.
_SIGNING_CONTEXT = "tta-studio-media-token-v1"


class StudioMediaToken(CamelCaseModel):
    """A token for the ``token`` query parameter of the media endpoints."""

    token: str
    expires_at: datetime


class StudioMediaTokens:
    """Mints and verifies media tokens."""

    def __init__(
        self, signing_key: str, ttl_sec: int, clock: Callable[[], float] = time.time
    ) -> None:
        """Create the token service.

        Args:
            signing_key: Secret of the service; changing it invalidates all tokens.
            ttl_sec: Lifetime of new tokens.
            clock: Returns the current Unix time.
        """
        self._signing_key = signing_key.encode("utf-8")
        self._ttl_sec = ttl_sec
        self._clock = clock

    def mint(self, project_id: UUID) -> StudioMediaToken:
        """Return a new token for the media of one project."""
        expires = math.ceil(self._clock()) + self._ttl_sec
        signature = self._sign(project_id, str(expires))
        return StudioMediaToken(
            token=f"{expires}{_SEPARATOR}{signature}",
            expires_at=datetime.fromtimestamp(expires, UTC),
        )

    def verify(self, token: str, project_id: UUID) -> bool:
        """Return whether the token is authentic, unexpired and made for this project."""
        expires, _, signature = token.partition(_SEPARATOR)
        expected = self._sign(project_id, expires)
        if not hmac.compare_digest(signature.encode("utf-8"), expected.encode("utf-8")):
            return False
        # Only this service can have signed the expiry, so it is known to be a number.
        return self._clock() < int(expires)

    def _sign(self, project_id: UUID, expires: str) -> str:
        message = "\n".join((_SIGNING_CONTEXT, str(project_id), expires)).encode("utf-8")
        digest = hmac.new(self._signing_key, message, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
