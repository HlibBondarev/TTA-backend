"""Match Studio settings, browser origins and credential redaction in logs (#277)."""

from __future__ import annotations

import io
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from uvicorn.logging import AccessFormatter

from video_analyzer.config import Settings
from video_analyzer.logging_utils import (
    SensitiveQueryParamFilter,
    configure_safe_http_logging,
    redact_sensitive_text,
)

FRONTEND_ORIGINS = ("http://localhost:5173", "https://tta-frontend.vercel.app")


@pytest.fixture(autouse=True)
def _no_studio_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("STUDIO_PROJECTS_DIR", "STUDIO_ALLOWED_ORIGINS", "STUDIO_MEDIA_TOKEN_TTL_SEC"):
        monkeypatch.delenv(name, raising=False)


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"work_dir": None}, Path("studio_projects")),
        ({"work_dir": " "}, Path("studio_projects")),
        ({"work_dir": "D:/work"}, Path("D:/work/studio_projects")),
        ({"work_dir": "D:/work", "studio_projects_dir": " "}, Path("D:/work/studio_projects")),
        ({"work_dir": "D:/work", "studio_projects_dir": "E:/матчі"}, Path("E:/матчі")),
    ],
)
def test_projects_folder_defaults_to_the_work_dir(values: dict[str, Any], expected: Path) -> None:
    assert _settings(**values).resolved_studio_projects_dir == expected


@pytest.mark.parametrize(
    "raw",
    [
        "http://localhost:5173, https://tta-frontend.vercel.app",
        '["http://localhost:5173", "https://tta-frontend.vercel.app"]',
        ["http://localhost:5173", "https://tta-frontend.vercel.app", "http://LOCALHOST:5173"],
    ],
)
def test_origins_are_read_from_text_json_and_lists(raw: str | list[str]) -> None:
    assert _settings(studio_allowed_origins=raw).resolved_studio_allowed_origins == FRONTEND_ORIGINS


def test_origins_are_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _settings().resolved_studio_allowed_origins == ()

    monkeypatch.setenv("STUDIO_ALLOWED_ORIGINS", ",".join(FRONTEND_ORIGINS))

    assert _settings().resolved_studio_allowed_origins == FRONTEND_ORIGINS


@pytest.mark.parametrize(
    ("raw", "sent_by_browsers"),
    [
        ("https://tta-frontend.vercel.app:443", "https://tta-frontend.vercel.app"),
        ("http://studio.local:80/", "http://studio.local"),
        ("http://studio.local:443", "http://studio.local:443"),
        ("https://studio.local:80", "https://studio.local:80"),
        ("http://localhost:8080", "http://localhost:8080"),
        ("http://[::1]:5173", "http://[::1]:5173"),
    ],
)
def test_only_the_default_port_is_left_out_of_an_origin(raw: str, sent_by_browsers: str) -> None:
    origins = _settings(studio_allowed_origins=raw).resolved_studio_allowed_origins

    assert origins == (sent_by_browsers,)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("*", "Wildcard origins are not allowed"),
        ("https://*.vercel.app", "Wildcard origins are not allowed"),
        ("http://localhost:5173,*", "Wildcard origins are not allowed"),
        ("https://tta-frontend.vercel.app/studio", "must contain only scheme, host, and port"),
        ("ftp://studio.local", "scheme"),
        ('{"origin": "http://localhost:5173"}', "scheme"),
        (5173, "STUDIO_ALLOWED_ORIGINS"),
    ],
)
def test_unsafe_or_malformed_origins_are_rejected(raw: Any, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _settings(studio_allowed_origins=raw)


def test_callback_origins_still_keep_the_default_port() -> None:
    settings = _settings(callback_allowed_origins="https://backend.tta.local")

    assert settings.resolved_callback_allowed_origins == ("https://backend.tta.local:443",)


def test_media_token_lifetime_has_a_default_and_bounds() -> None:
    assert _settings().studio_media_token_ttl_sec == 14400
    for seconds in (59, 86401):
        with pytest.raises(ValidationError):
            _settings(studio_media_token_ttl_sec=seconds)


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        ("/review-video?token=17.abc", "/review-video?token=[REDACTED]"),
        ("/native-crop?x=0.1&token=17.a-b_c&y=1", "/native-crop?x=0.1&token=[REDACTED]&y=1"),
        ("GET 'https://api.test/?api_key=secret'", "GET 'https://api.test/?api_key=[REDACTED]'"),
        ("/list?page_token=5&tokens=6", "/list?page_token=5&tokens=6"),
    ],
)
def test_tokens_and_api_keys_are_masked_in_urls(text: str, redacted: str) -> None:
    assert redact_sensitive_text(text) == redacted


@pytest.fixture
def access_log() -> Iterator[io.StringIO]:
    """Attach a handler formatted like uvicorn's own to its access logger."""
    logger = logging.getLogger("uvicorn.access")
    level, propagate, filters = logger.level, logger.propagate, list(logger.filters)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(AccessFormatter('"%(request_line)s" %(status_code)s', use_colors=False))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    yield stream
    logger.removeHandler(handler)
    logger.setLevel(level)
    logger.propagate = propagate
    logger.filters[:] = filters


def test_access_log_hides_media_tokens_and_keeps_its_format(access_log: io.StringIO) -> None:
    configure_safe_http_logging()
    configure_safe_http_logging()
    logger = logging.getLogger("uvicorn.access")
    path = "/v1/studio/projects/1/review-video?token=1766.signature"

    logger.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:50000", "GET", path, "1.1", 206)

    assert access_log.getvalue() == (
        '"GET /v1/studio/projects/1/review-video?token=[REDACTED] HTTP/1.1" 206 Partial Content\n'
    )
    assert logger.level == logging.INFO
    assert sum(isinstance(item, SensitiveQueryParamFilter) for item in logger.filters) == 1
