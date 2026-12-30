"""Dual-team studio snapshot: .NET contract parity, validation and the guarded loaders."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from tests.protocol_support import LINEUP_SIZE, studio_payload
from tests.support import load_sample_snapshot
from video_analyzer.config import INTERNAL_API_KEY_HEADER
from video_analyzer.schemas import (
    EventDefinitionPairSnapshot,
    EventDefinitionSnapshot,
    LineupEntry,
    MatchInfoSnapshot,
    MatchStudioSnapshot,
    SportConfigurationSnapshot,
    SportSnapshot,
    StudioTeamsSnapshot,
    TeamRef,
)
from video_analyzer.snapshot_source import (
    SnapshotSourceError,
    build_studio_snapshot_url,
    fetch_studio_snapshot,
    load_studio_snapshot_file,
)
from video_analyzer.sport import UnsupportedSnapshotError, ensure_system_snapshot

MATCH_ID = "30000000-0000-0000-0000-000000000001"
BASE_URL = "https://tta.test"
SECRET_KEY = "test-internal-key-273-do-not-leak"
CUSTOM_DEFINITION_ID = "11111111-2222-4333-8444-555555555555"
UNKNOWN_SPORT_ID = "7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a6b"
_DTO_DIR = (
    Path(__file__).resolve().parents[3] / "TTA.BusinessLogic" / "Features" / "Matches" / "DTOs"
)

Handler = Callable[[httpx.Request], httpx.Response]


def _client(handler: Handler, **kwargs: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)


def _recording(captured: list[httpx.Request], payload: dict[str, Any] | None = None) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=payload or studio_payload())

    return handler


def _with_custom_definition() -> dict[str, Any]:
    payload = studio_payload()
    payload["eventDefinitions"][0]["id"] = CUSTOM_DEFINITION_ID
    return payload


def _with_unknown_sport() -> dict[str, Any]:
    payload = studio_payload()
    payload["sport"]["id"] = UNKNOWN_SPORT_ID
    return payload


# --------------------------------------------------------------------- contract


def _record_fields(source: str, record: str) -> set[str]:
    """camelCase JSON names of the positional parameters of a C# record."""
    match = re.search(rf"public record {record}\((.*?)\);", source, re.DOTALL)
    assert match is not None, record
    names = [part.split("=")[0].split()[-1] for part in match.group(1).split(",")]
    return {name[0].lower() + name[1:] for name in names}


@pytest.mark.parametrize(
    ("file_name", "record", "model"),
    [
        ("MatchStudioSnapshotResponse.cs", "MatchStudioSnapshotResponse", MatchStudioSnapshot),
        ("MatchStudioSnapshotResponse.cs", "MatchStudioTeamsResponse", StudioTeamsSnapshot),
        ("MatchAnalysisSnapshotResponse.cs", "MatchAnalysisMatchResponse", MatchInfoSnapshot),
        ("MatchAnalysisSnapshotResponse.cs", "MatchAnalysisTeamResponse", TeamRef),
        ("MatchAnalysisSnapshotResponse.cs", "MatchAnalysisSportResponse", SportSnapshot),
        (
            "MatchAnalysisSnapshotResponse.cs",
            "MatchAnalysisSportConfigurationResponse",
            SportConfigurationSnapshot,
        ),
        ("MatchAnalysisSnapshotResponse.cs", "MatchAnalysisLineupPlayerResponse", LineupEntry),
        (
            "MatchAnalysisSnapshotResponse.cs",
            "MatchAnalysisEventDefinitionResponse",
            EventDefinitionSnapshot,
        ),
        (
            "MatchAnalysisSnapshotResponse.cs",
            "MatchAnalysisEventDefinitionPairResponse",
            EventDefinitionPairSnapshot,
        ),
    ],
)
def test_model_fields_equal_the_dotnet_record(
    file_name: str, record: str, model: type[BaseModel]
) -> None:
    source = (_DTO_DIR / file_name).read_text(encoding="utf-8-sig").replace("\r\n", "\n")

    aliases = {field.alias for field in model.model_fields.values()}

    assert aliases == _record_fields(source, record)


def test_snapshot_parses_both_lineups_and_round_trips() -> None:
    snapshot = MatchStudioSnapshot.model_validate(studio_payload())

    assert (len(snapshot.home_lineup), len(snapshot.guest_lineup)) == (LINEUP_SIZE, LINEUP_SIZE)
    assert set(snapshot.model_dump(by_alias=True)) == set(studio_payload())


@pytest.mark.parametrize("lineup", ["homeLineup", "guestLineup"])
def test_single_team_snapshot_with_one_empty_lineup_is_accepted(lineup: str) -> None:
    snapshot = MatchStudioSnapshot.model_validate(studio_payload(**{lineup: []}))

    assert ensure_system_snapshot(snapshot).key == "water_polo"


def test_duplicate_or_missing_event_definitions_are_rejected() -> None:
    definitions = studio_payload()["eventDefinitions"]

    with pytest.raises(ValidationError, match="unique id"):
        MatchStudioSnapshot.model_validate(
            studio_payload(eventDefinitions=[*definitions, definitions[0]])
        )
    with pytest.raises(ValidationError, match="eventDefinitions"):
        MatchStudioSnapshot.model_validate(studio_payload(eventDefinitions=[]))


def test_both_snapshot_kinds_share_the_system_catalog_check() -> None:
    studio = MatchStudioSnapshot.model_validate(studio_payload())
    assert ensure_system_snapshot(studio).key == ensure_system_snapshot(load_sample_snapshot()).key

    for payload, offending in (
        (_with_custom_definition(), CUSTOM_DEFINITION_ID),
        (_with_unknown_sport(), UNKNOWN_SPORT_ID),
    ):
        with pytest.raises(UnsupportedSnapshotError, match=offending):
            ensure_system_snapshot(MatchStudioSnapshot.model_validate(payload))


# --------------------------------------------------------------------- file


def test_load_studio_snapshot_file(tmp_path: Path) -> None:
    path = tmp_path / "studio.json"
    path.write_text(json.dumps(studio_payload()), encoding="utf-8")

    assert str(load_studio_snapshot_file(path).match.id) == MATCH_ID


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "not valid JSON"),
        (json.dumps({"match": {}}), "studio-snapshot contract"),
        (json.dumps(_with_custom_definition()), CUSTOM_DEFINITION_ID),
        (json.dumps(_with_unknown_sport()), UNKNOWN_SPORT_ID),
    ],
)
def test_load_studio_snapshot_file_rejects_bad_content(
    tmp_path: Path, content: str, message: str
) -> None:
    path = tmp_path / "bad.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(SnapshotSourceError, match=message):
        load_studio_snapshot_file(path)
    with pytest.raises(SnapshotSourceError, match="cannot read"):
        load_studio_snapshot_file(tmp_path / "missing.json")


# --------------------------------------------------------------------- HTTP


def test_fetch_calls_the_studio_endpoint_with_one_key_header(
    caplog: pytest.LogCaptureFixture,
) -> None:
    captured: list[httpx.Request] = []
    caplog.set_level(logging.DEBUG)

    snapshot = fetch_studio_snapshot(
        f"{BASE_URL}/root/", MATCH_ID, client=_client(_recording(captured)), api_key=SECRET_KEY
    )

    assert isinstance(snapshot, MatchStudioSnapshot)
    assert [request.method for request in captured] == ["GET"]
    assert captured[0].url.path == f"/root/api/matches/{MATCH_ID}/studio-snapshot"
    assert captured[0].headers.get_list(INTERNAL_API_KEY_HEADER) == [SECRET_KEY]
    assert SECRET_KEY not in caplog.text


def test_fetch_without_a_key_warns_about_the_studio_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    captured: list[httpx.Request] = []
    caplog.set_level(logging.WARNING, logger="video_analyzer.snapshot_source")

    fetch_studio_snapshot("http://tta.test", MATCH_ID, client=_client(_recording(captured)))

    assert INTERNAL_API_KEY_HEADER not in captured[0].headers
    assert "studio-snapshot" in caplog.text


@pytest.mark.parametrize(
    ("base_url", "match_id", "message"),
    [
        ("ftp://tta.test", MATCH_ID, "http"),
        ("https://user:pw@tta.test", MATCH_ID, "credentials"),
        ("https://tta.test?x=1", MATCH_ID, "query"),
        ("https://tta.test:99999", MATCH_ID, "malformed"),
        ("http://tta.test", MATCH_ID, "plain HTTP"),
        (BASE_URL, "../../etc/passwd", "valid UUID"),
    ],
)
def test_fetch_refuses_unsafe_input_without_sending_a_request(
    base_url: str, match_id: str, message: str
) -> None:
    captured: list[httpx.Request] = []
    client = _client(_recording(captured))

    with pytest.raises(SnapshotSourceError, match=message) as exc_info:
        fetch_studio_snapshot(base_url, match_id, client=client, api_key=SECRET_KEY)

    assert captured == []
    assert SECRET_KEY not in str(exc_info.value)


def test_fetch_never_follows_redirects() -> None:
    hosts: list[str] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})

    client = _client(redirect, follow_redirects=True)

    with pytest.raises(SnapshotSourceError, match="HTTP 302"):
        fetch_studio_snapshot(BASE_URL, MATCH_ID, client=client, api_key=SECRET_KEY)

    assert hosts == ["tta.test"]


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_fetch_errors_never_relay_an_echoed_key(status: int) -> None:
    client = _client(lambda _: httpx.Response(status, text=f"{SECRET_KEY} is wrong"))

    with pytest.raises(SnapshotSourceError, match=f"HTTP {status}") as exc_info:
        fetch_studio_snapshot(BASE_URL, MATCH_ID, client=client, api_key=SECRET_KEY)

    assert SECRET_KEY not in str(exc_info.value)


def test_fetch_enforces_the_contract_and_the_system_catalog() -> None:
    analysis_payload = load_sample_snapshot().model_dump(mode="json", by_alias=True)
    for payload, message in (
        (analysis_payload["sport"], "studio-snapshot contract"),
        (_with_custom_definition(), CUSTOM_DEFINITION_ID),
        (_with_unknown_sport(), UNKNOWN_SPORT_ID),
    ):
        client = _client(_recording([], payload))
        with pytest.raises(SnapshotSourceError, match=message):
            fetch_studio_snapshot(BASE_URL, MATCH_ID, client=client)


def test_studio_url_uses_the_canonical_match_id() -> None:
    url = build_studio_snapshot_url("HTTP://Tta.Test:8080/", MATCH_ID.upper())

    assert url == f"http://tta.test:8080/api/matches/{MATCH_ID}/studio-snapshot"
