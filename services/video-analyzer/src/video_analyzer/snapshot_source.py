"""Loading match snapshots from a local JSON file or the .NET snapshot endpoints.

Two contracts are supported: the single-team ``analysis-snapshot`` and the dual-team
``studio-snapshot``. Both share the URL validation, transport, redaction and catalog checks.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID

import httpx
from pydantic import ValidationError

from video_analyzer.config import INTERNAL_API_KEY_HEADER, is_loopback_host
from video_analyzer.schemas.request import MatchSnapshot, MatchStudioSnapshot
from video_analyzer.sport.context import ensure_system_snapshot
from video_analyzer.sport.profile import UnsupportedSnapshotError

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_SNAPSHOT_PATH_TEMPLATE = "api/matches/{match_id}/teams/{team_id}/analysis-snapshot"
_STUDIO_SNAPSHOT_PATH_TEMPLATE = "api/matches/{match_id}/studio-snapshot"
_ERROR_DETAIL_MAX_CHARS = 200
_REDACTED = "[REDACTED]"
_SECURE_SCHEME = "https"
_AUTH_REJECTED_STATUSES = frozenset({httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN})
_PRINTABLE_ASCII_MIN = 0x21
_PRINTABLE_ASCII_MAX = 0x7E

logger = logging.getLogger(__name__)


class SnapshotSourceError(Exception):
    """A snapshot could not be loaded; the message is safe to show to a CLI user."""


@dataclass(frozen=True, slots=True)
class _SnapshotContract[SnapshotT: (MatchSnapshot, MatchStudioSnapshot)]:
    """One .NET snapshot endpoint: its public name and the model of its payload."""

    name: str
    model: type[SnapshotT]


_ANALYSIS_CONTRACT = _SnapshotContract("analysis-snapshot", MatchSnapshot)
_STUDIO_CONTRACT = _SnapshotContract("studio-snapshot", MatchStudioSnapshot)


def load_snapshot_file(path: Path) -> MatchSnapshot:
    """Parse a snapshot JSON file (the saved response of the analysis-snapshot endpoint)."""
    return _load_file(path, _ANALYSIS_CONTRACT)


def load_studio_snapshot_file(path: Path) -> MatchStudioSnapshot:
    """Parse a dual-team snapshot JSON file (a saved ``studio-snapshot`` response).

    Raises:
        SnapshotSourceError: When the file is unreadable, is not valid JSON, or does not hold
            a system studio snapshot.
    """
    return _load_file(path, _STUDIO_CONTRACT)


def _load_file[SnapshotT: (MatchSnapshot, MatchStudioSnapshot)](
    path: Path, contract: _SnapshotContract[SnapshotT]
) -> SnapshotT:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise SnapshotSourceError(f"cannot read snapshot file {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SnapshotSourceError(f"snapshot file {path} is not valid JSON: {exc}") from exc
    return _validate_snapshot(raw, contract, origin=str(path))


def _normalize_base_url(base_url: str) -> str:
    """Return a canonical ``scheme://host[:port][/prefix]`` base URL or raise.

    Only plain http(s) origins are accepted: no credentials, query, fragment or params, and a
    valid port when one is given.
    """
    try:
        parsed = urlparse(base_url.strip())
        port = parsed.port
    except ValueError as exc:
        raise SnapshotSourceError(f"API base URL is malformed: {exc}") from exc
    if parsed.scheme not in _ALLOWED_SCHEMES or not parsed.hostname:
        raise SnapshotSourceError("API base URL must be an absolute http(s) URL with a host.")
    if parsed.username is not None or parsed.password is not None:
        raise SnapshotSourceError("API base URL must not contain embedded credentials.")
    if parsed.query or parsed.fragment or parsed.params:
        raise SnapshotSourceError("API base URL must not contain a query, params or fragment.")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    netloc = host if port is None else f"{host}:{port}"
    return f"{parsed.scheme}://{netloc}{parsed.path.rstrip('/')}"


def _normalize_uuid(value: UUID | str, label: str) -> UUID:
    """Return ``value`` as a canonical UUID; anything else cannot reach the URL path."""
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (ValueError, AttributeError, TypeError) as exc:
        raise SnapshotSourceError(f"{label} must be a valid UUID.") from exc


def build_snapshot_url(base_url: str, match_id: UUID | str, team_id: UUID | str) -> str:
    """Build the validated analysis-snapshot URL from a base URL and two UUIDs."""
    base = _normalize_base_url(base_url)
    match_uuid = _normalize_uuid(match_id, "match id")
    team_uuid = _normalize_uuid(team_id, "team id")
    path = _SNAPSHOT_PATH_TEMPLATE.format(match_id=match_uuid, team_id=team_uuid)
    return f"{base}/{path}"


def build_studio_snapshot_url(base_url: str, match_id: UUID | str) -> str:
    """Build the validated studio-snapshot URL from a base URL and a match UUID."""
    base = _normalize_base_url(base_url)
    match_uuid = _normalize_uuid(match_id, "match id")
    return f"{base}/{_STUDIO_SNAPSHOT_PATH_TEMPLATE.format(match_id=match_uuid)}"


def fetch_snapshot(
    base_url: str,
    match_id: UUID | str,
    team_id: UUID | str,
    timeout_sec: float = 30.0,
    client: httpx.Client | None = None,
    api_key: str | None = None,
    allow_insecure_http: bool = False,
) -> MatchSnapshot:
    """Fetch and validate ``GET api/matches/{matchId}/teams/{teamId}/analysis-snapshot``.

    Redirects are never followed, so the internal API key header is never forwarded to
    another host. Inputs are validated before any request is issued. The key is only sent
    over HTTPS or to a loopback host unless ``allow_insecure_http`` is set. The key value is
    never logged or included in an exception message.

    Args:
        client: Optional preconfigured client (used by tests with a mocked transport).
        api_key: Internal API key sent as the ``X-Internal-Api-Key`` header. When empty or
            ``None`` the request is sent without it and one warning is logged.
        allow_insecure_http: Explicit opt-in to send the key over plain HTTP to a
            non-loopback host (``TTA_API_ALLOW_INSECURE_HTTP``).

    Raises:
        SnapshotSourceError: On an invalid URL, id or API key, HTTP error status, rejected
            credentials, network failure, malformed JSON, or a payload that does not match
            the snapshot contract.
    """
    url = build_snapshot_url(base_url, match_id, team_id)
    return _fetch(url, _ANALYSIS_CONTRACT, timeout_sec, client, api_key, allow_insecure_http)


def fetch_studio_snapshot(
    base_url: str,
    match_id: UUID | str,
    timeout_sec: float = 30.0,
    client: httpx.Client | None = None,
    api_key: str | None = None,
    allow_insecure_http: bool = False,
) -> MatchStudioSnapshot:
    """Fetch and validate ``GET api/matches/{matchId}/studio-snapshot``.

    Applies the same safeguards as :func:`fetch_snapshot`: validated inputs, no redirects, the
    internal API key only over HTTPS or to a loopback host, and no key in logs or errors.

    Args:
        base_url: TTA .NET API base URL.
        match_id: Match to load.
        timeout_sec: Request timeout.
        client: Optional preconfigured client (used by tests with a mocked transport).
        api_key: Internal API key sent as the ``X-Internal-Api-Key`` header.
        allow_insecure_http: Explicit opt-in to send the key over plain HTTP to a
            non-loopback host.

    Raises:
        SnapshotSourceError: See :func:`fetch_snapshot`.
    """
    url = build_studio_snapshot_url(base_url, match_id)
    return _fetch(url, _STUDIO_CONTRACT, timeout_sec, client, api_key, allow_insecure_http)


def _fetch[SnapshotT: (MatchSnapshot, MatchStudioSnapshot)](
    url: str,
    contract: _SnapshotContract[SnapshotT],
    timeout_sec: float,
    client: httpx.Client | None,
    api_key: str | None,
    allow_insecure_http: bool,
) -> SnapshotT:
    """Send one guarded GET request and validate its payload against ``contract``."""
    headers = _build_auth_headers(api_key, contract.name)
    if headers:
        _ensure_secure_transport(url, allow_insecure_http)
    try:
        if client is not None:
            response = client.get(url, headers=headers, timeout=timeout_sec, follow_redirects=False)
        else:
            with httpx.Client(timeout=timeout_sec, follow_redirects=False) as owned_client:
                response = owned_client.get(url, headers=headers)
    except httpx.InvalidURL as exc:
        raise SnapshotSourceError(f"API base URL is invalid: {exc}") from exc
    except httpx.HTTPError as exc:
        raise SnapshotSourceError(f"request to the snapshot API failed: {exc}") from exc

    if response.status_code != httpx.codes.OK:
        raise SnapshotSourceError(_describe_http_error(response, api_key, contract.name))
    try:
        raw = response.json()
    except ValueError as exc:
        raise SnapshotSourceError(
            "snapshot API returned a response that is not valid JSON."
        ) from exc
    return _validate_snapshot(raw, contract, origin="snapshot API response")


def _build_auth_headers(api_key: str | None, contract_name: str) -> dict[str, str]:
    """Return the internal API key header, or no headers (with a warning) when unset."""
    key = (api_key or "").strip()
    if not key:
        logger.warning(
            "INTERNAL_API_KEY is not configured; sending the %s request without %s, which the "
            "API may reject.",
            contract_name,
            INTERNAL_API_KEY_HEADER,
        )
        return {}
    if not all(_PRINTABLE_ASCII_MIN <= ord(char) <= _PRINTABLE_ASCII_MAX for char in key):
        raise SnapshotSourceError(
            "INTERNAL_API_KEY contains characters that are not allowed in an HTTP header."
        )
    return {INTERNAL_API_KEY_HEADER: key}


def _ensure_secure_transport(url: str, allow_insecure_http: bool) -> None:
    """Refuse to send the key in clear text to a non-loopback host unless explicitly allowed."""
    parsed = urlparse(url)
    if parsed.scheme == _SECURE_SCHEME or allow_insecure_http:
        return
    if is_loopback_host(parsed.hostname or ""):
        return
    raise SnapshotSourceError(
        "refusing to send INTERNAL_API_KEY over plain HTTP to a non-loopback host; use an "
        "https:// API base URL or set TTA_API_ALLOW_INSECURE_HTTP=true for development."
    )


def _describe_http_error(response: httpx.Response, api_key: str | None, contract_name: str) -> str:
    if response.status_code in _AUTH_REJECTED_STATUSES:
        return (
            f"{contract_name} rejected the internal API key (HTTP {response.status_code}); "
            "check INTERNAL_API_KEY."
        )
    detail = _redact(response.text, api_key).strip()[:_ERROR_DETAIL_MAX_CHARS]
    suffix = f": {detail}" if detail else ""
    return f"snapshot API returned HTTP {response.status_code}{suffix}"


def _redact(text: str, api_key: str | None) -> str:
    """Replace every occurrence of the configured key so error details never relay it."""
    key = (api_key or "").strip()
    return text.replace(key, _REDACTED) if key else text


def _validate_snapshot[SnapshotT: (MatchSnapshot, MatchStudioSnapshot)](
    raw: object, contract: _SnapshotContract[SnapshotT], origin: str
) -> SnapshotT:
    try:
        snapshot = contract.model.model_validate(raw)
    except ValidationError as exc:
        raise SnapshotSourceError(
            f"{origin} does not match the {contract.name} contract: "
            f"{_summarize_validation_error(exc)}"
        ) from exc
    try:
        ensure_system_snapshot(snapshot)
    except UnsupportedSnapshotError as exc:
        raise SnapshotSourceError(f"{origin} is not a system snapshot: {exc}") from exc
    return snapshot


def _summarize_validation_error(exc: ValidationError) -> str:
    first = exc.errors()[0]
    location = ".".join(str(part) for part in first["loc"]) or "<root>"
    return f"{exc.error_count()} error(s), first at '{location}': {first['msg']}"
