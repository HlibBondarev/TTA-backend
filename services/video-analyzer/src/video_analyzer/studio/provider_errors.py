"""Makes the error texts of the model providers safe to log, to store and to return."""

from __future__ import annotations

from video_analyzer.config import Settings
from video_analyzer.logging_utils import redact_secrets, redact_sensitive_text


def redact_provider_keys(text: str, settings: Settings) -> str:
    """Remove the API keys of Gemini and Roboflow from a text."""
    keys = (settings.gemini_api_key, settings.roboflow_api_key)
    return redact_secrets(redact_sensitive_text(text), keys)
