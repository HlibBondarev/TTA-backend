"""Project-scoped media tokens (#277)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from video_analyzer.studio.media_tokens import StudioMediaTokens

NOW = 1_766_000_000.4
TTL_SEC = 600
EXPIRES = 1_766_000_601
SIGNING_KEY = "signing-key-of-the-service"
PROJECT_ID = UUID("11111111-2222-4333-8444-555555555555")


def _tokens(now: float = NOW, key: str = SIGNING_KEY) -> StudioMediaTokens:
    return StudioMediaTokens(key, TTL_SEC, clock=lambda: now)


def test_token_is_valid_for_its_project_until_it_expires() -> None:
    minted = _tokens().mint(PROJECT_ID)

    assert minted.expires_at == datetime.fromtimestamp(EXPIRES, UTC)
    assert _tokens().verify(minted.token, PROJECT_ID)
    assert _tokens(now=EXPIRES - 0.001).verify(minted.token, PROJECT_ID)
    assert not _tokens(now=EXPIRES).verify(minted.token, PROJECT_ID)


def test_token_opens_no_other_project_and_no_other_service() -> None:
    token = _tokens().mint(PROJECT_ID).token

    assert not _tokens().verify(token, uuid4())
    assert not _tokens(key="another-key").verify(token, PROJECT_ID)


def test_token_is_url_safe_and_does_not_reveal_the_key() -> None:
    token = _tokens().mint(PROJECT_ID).token

    assert token.replace(".", "").replace("-", "").replace("_", "").isalnum()
    assert SIGNING_KEY not in token


@pytest.mark.parametrize(
    "tamper",
    [
        lambda expires, signature: f"{int(expires) + 3600}.{signature}",
        lambda expires, signature: f"{expires}.{signature[:-1]}",
        lambda expires, signature: f"{expires}.{signature.swapcase()}",
        lambda expires, signature: f"{expires}{signature}",
        lambda expires, signature: signature,
        lambda expires, signature: f"{expires}.",
        lambda expires, signature: f".{signature}",
        lambda expires, signature: "",
        lambda expires, signature: "ключ.підпис",
    ],
)
def test_changed_or_malformed_tokens_are_rejected(tamper: Callable[[str, str], str]) -> None:
    expires, signature = _tokens().mint(PROJECT_ID).token.split(".")

    assert not _tokens().verify(tamper(expires, signature), PROJECT_ID)
