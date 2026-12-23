"""Logging helpers and sensitive-credential redaction filters."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable

_REDACTED = "[REDACTED]"


def _in_any_encoding(name: str) -> str:
    """Return a pattern that also matches ``name`` with percent-encoded characters.

    Servers decode a name before they compare it, but a logged URL stays as it was sent.
    """
    return "".join(f"(?:{char}|%{ord(char):02x}|%{ord(char.upper()):02x})" for char in name)


_SENSITIVE_QUERY_RE = re.compile(
    rf"([?&](?:{_in_any_encoding('api_key')}|{_in_any_encoding('token')})=)[^&\s\"'<>]+",
    re.IGNORECASE,
)
_HTTP_CLIENT_LOGGERS = ("httpx", "httpcore")
# Uvicorn logs the full request path of every call, including the media tokens of Match Studio.
_ACCESS_LOGGER = "uvicorn.access"


def redact_sensitive_text(text: str) -> str:
    """Redact API key and token query parameters from URLs, logs, and error messages."""
    return _SENSITIVE_QUERY_RE.sub(rf"\1{_REDACTED}", text)


def redact_secrets(text: str, secrets: Iterable[str]) -> str:
    """Replace every occurrence of the given secrets; blank ones are ignored."""
    for secret in secrets:
        if secret.strip():
            text = text.replace(secret.strip(), _REDACTED)
    return text


class SensitiveQueryParamFilter(logging.Filter):
    """Logging filter masking sensitive query parameters such as api_key and token."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            # Redacted in place: uvicorn's access formatter unpacks the original arguments.
            record.args = tuple(_redact_argument(argument) for argument in record.args)
        try:
            rendered = record.getMessage()
        except Exception:
            # Unformattable records are passed through untouched.
            rendered = None
        if rendered is not None:
            redacted = redact_sensitive_text(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
        return True


def _redact_argument(argument: object) -> object:
    return redact_sensitive_text(argument) if isinstance(argument, str) else argument


def configure_safe_http_logging() -> None:
    """Suppress verbose httpx INFO URL logs and redact credentials in logged URLs."""
    redaction_filter = SensitiveQueryParamFilter()
    for logger_name in _HTTP_CLIENT_LOGGERS:
        http_logger = logging.getLogger(logger_name)
        _add_redaction_filter(http_logger, redaction_filter)
        if http_logger.level == logging.NOTSET or http_logger.level < logging.WARNING:
            http_logger.setLevel(logging.WARNING)
    _add_redaction_filter(logging.getLogger(_ACCESS_LOGGER), redaction_filter)


def _add_redaction_filter(target: logging.Logger, redaction_filter: logging.Filter) -> None:
    if not any(isinstance(existing, SensitiveQueryParamFilter) for existing in target.filters):
        target.addFilter(redaction_filter)
