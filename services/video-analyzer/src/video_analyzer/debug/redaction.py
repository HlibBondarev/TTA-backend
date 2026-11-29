"""Redaction of player names and secrets from JSON-ready debug artifact payloads."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from video_analyzer.config import Settings
from video_analyzer.schemas.request import LineupEntry

REDACTED_NAME = "[redacted-name]"
REDACTED_SECRET = "[redacted-secret]"
# Shorter terms would also match unrelated words inside free text.
_MIN_NAME_LENGTH = 2
_MIN_SECRET_LENGTH = 4


class ArtifactRedactor:
    """Replaces lineup names and configured secrets inside every string of a payload."""

    def __init__(self, names: Iterable[str] = (), secrets: Iterable[str] = ()) -> None:
        self._name_pattern = _word_pattern(
            name for name in names if len(name.strip()) >= _MIN_NAME_LENGTH
        )
        self._secret_pattern = _literal_pattern(
            secret for secret in secrets if len(secret.strip()) >= _MIN_SECRET_LENGTH
        )

    @classmethod
    def for_job(cls, lineup: Iterable[LineupEntry], settings: Settings) -> ArtifactRedactor:
        """Build a redactor for the lineup names and API keys of one job."""
        names: list[str] = []
        for entry in lineup:
            full_name = f"{entry.first_name} {entry.last_name}"
            names.extend([entry.first_name, entry.last_name, full_name])
        secrets = (
            settings.gemini_api_key,
            settings.roboflow_api_key,
            settings.internal_api_key,
            settings.callback_api_key,
        )
        return cls(names=names, secrets=secrets)

    def redact(self, payload: Any) -> Any:
        """Return a copy of a JSON-ready ``payload`` with every string value redacted."""
        if isinstance(payload, str):
            return self._redact_text(payload)
        if isinstance(payload, dict):
            return {key: self.redact(value) for key, value in payload.items()}
        if isinstance(payload, list):
            return [self.redact(value) for value in payload]
        return payload

    def _redact_text(self, text: str) -> str:
        if self._secret_pattern is not None:
            text = self._secret_pattern.sub(REDACTED_SECRET, text)
        if self._name_pattern is not None:
            text = self._name_pattern.sub(REDACTED_NAME, text)
        return text


def _word_pattern(terms: Iterable[str]) -> re.Pattern[str] | None:
    """Case-insensitive whole-word alternation, longest term first (full names win)."""
    unique = sorted({term.strip() for term in terms}, key=len, reverse=True)
    if not unique:
        return None
    alternation = "|".join(re.escape(term) for term in unique)
    return re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", re.IGNORECASE)


def _literal_pattern(terms: Iterable[str]) -> re.Pattern[str] | None:
    unique = sorted({term.strip() for term in terms}, key=len, reverse=True)
    if not unique:
        return None
    return re.compile("|".join(re.escape(term) for term in unique))
