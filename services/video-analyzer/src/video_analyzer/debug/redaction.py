"""Redaction of player names and secrets from JSON-ready debug artifact payloads.

Secrets are replaced in every string. Lineup names are replaced only in free-text fields written
by the models (evidence, rationale and hints), so a name such as "Left" can never corrupt typed
values like ``tracked_attack_direction`` or ``acting_team``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from video_analyzer.config import Settings
from video_analyzer.schemas.request import LineupEntry

REDACTED_NAME = "[redacted-name]"
REDACTED_SECRET = "[redacted-secret]"
_MIN_SECRET_LENGTH = 4
# Model-written prose fields, in both the snake_case Gemini payload and camelCase artifact form.
FREE_TEXT_FIELDS: frozenset[str] = frozenset(
    {
        "evidence",
        "rationale",
        "pool_zone_hint",
        "poolZoneHint",
        "cap_color_hint",
        "capColorHint",
        "actorCapColor",
    }
)


class ArtifactRedactor:
    """Replaces configured secrets in every string and lineup names in free-text fields."""

    def __init__(self, names: Iterable[str] = (), secrets: Iterable[str] = ()) -> None:
        self._name_pattern = _word_pattern(names)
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

    def redact(self, payload: Any, *, free_text: bool = False) -> Any:
        """Return a redacted copy of a JSON-ready ``payload``.

        Args:
            payload: JSON-ready value (dicts, lists, strings and scalars).
            free_text: Treat strings at this level as free text (names are redacted too);
                set automatically for values of :data:`FREE_TEXT_FIELDS` keys.
        """
        if isinstance(payload, str):
            return self._redact_text(payload, free_text)
        if isinstance(payload, dict):
            return {
                key: self.redact(value, free_text=key in FREE_TEXT_FIELDS)
                for key, value in payload.items()
            }
        if isinstance(payload, list):
            return [self.redact(value, free_text=free_text) for value in payload]
        return payload

    def _redact_text(self, text: str, free_text: bool) -> str:
        if self._secret_pattern is not None:
            text = self._secret_pattern.sub(REDACTED_SECRET, text)
        if free_text and self._name_pattern is not None:
            text = self._name_pattern.sub(REDACTED_NAME, text)
        return text


def _word_pattern(terms: Iterable[str]) -> re.Pattern[str] | None:
    """Case-insensitive whole-word alternation of nonempty terms, longest first (full names win)."""
    unique = sorted({term.strip() for term in terms} - {""}, key=len, reverse=True)
    if not unique:
        return None
    alternation = "|".join(re.escape(term) for term in unique)
    return re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", re.IGNORECASE)


def _literal_pattern(terms: Iterable[str]) -> re.Pattern[str] | None:
    unique = sorted({term.strip() for term in terms}, key=len, reverse=True)
    if not unique:
        return None
    return re.compile("|".join(re.escape(term) for term in unique))
