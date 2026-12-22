"""``POST /v1/studio/protocol/parse`` through the FastAPI application (mocked parser)."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.protocol_support import (
    FakeProtocolParser,
    image_base64,
    image_bytes,
    lineup_id,
    player,
    sheet_payload,
    studio_payload,
)
from tests.test_orchestrator_and_api import _build_mock_orchestrator
from video_analyzer.api.app import create_app
from video_analyzer.config import INTERNAL_API_KEY_HEADER, Settings
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.studio import protocol_image
from video_analyzer.studio.protocol_parser import (
    ProtocolExtractionError,
    ProtocolParserUnavailableError,
)

API_KEY = "secret-test-key"
URL = "/v1/studio/protocol/parse"
UNKNOWN_SPORT_ID = "7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a6b"


@pytest.fixture
def parser() -> FakeProtocolParser:
    return FakeProtocolParser()


@pytest.fixture
def client(parser: FakeProtocolParser, tmp_path: Path) -> Iterator[TestClient]:
    app = create_app(
        settings=Settings(_env_file=None, internal_api_key=API_KEY),
        orchestrator=_build_mock_orchestrator(work_dir=tmp_path),
        protocol_parser=parser,
    )
    with TestClient(app, headers={INTERNAL_API_KEY_HEADER: API_KEY}) as test_client:
        yield test_client


def _body(**overrides: Any) -> dict[str, Any]:
    return {"studioSnapshot": studio_payload(), "imageBase64": image_base64()} | overrides


@pytest.mark.parametrize("key", ["", "wrong-key"])
def test_api_key_is_required_before_anything_else(
    client: TestClient, parser: FakeProtocolParser, key: str
) -> None:
    for body in (_body(), {}):
        response = client.post(URL, json=body, headers={INTERNAL_API_KEY_HEADER: key})
        assert response.status_code == 401
    assert parser.images == []


def test_happy_path_returns_the_validated_protocol_in_camel_case(client: TestClient) -> None:
    response = client.post(URL, json=_body())

    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {
        "matchId",
        "header",
        "capColorMapping",
        "scoreSummary",
        "rosters",
        "events",
        "validation",
        "unplacedRosterHints",
        "geminiUsage",
    }
    assert payload["matchId"] == studio_payload()["match"]["id"]
    assert payload["capColorMapping"] == {
        "homeCapColor": "white",
        "guestCapColor": "blue",
        "source": "team_name_match",
        "confidence": 1.0,
    }
    assert payload["validation"]["isValid"] is True
    assert [check["name"] for check in payload["validation"]["checksums"]] == [
        "clock_monotonic",
        "running_score_continuity",
        "player_goal_tallies",
        "player_foul_counts",
    ]
    assert payload["events"][1] == {
        "rowIndex": 1,
        "periodNumber": 1,
        "clock": "7:10",
        "clockSeconds": 430,
        "normalizedMatchTimeSec": 50,
        "actionCode": "Г",
        "suggestedActionCode": None,
        "mappedEventDefinitionId": str(wp.GOAL),
        "isTeamEvent": False,
        "isDisqualification": False,
        "capNumber": 2,
        "capColor": "white",
        "teamSide": "home",
        "matchLineupId": str(lineup_id(1, 2)),
        "runningScore": "1-0",
        "whiteScore": 1,
        "blueScore": 0,
        "issueCodes": [],
        "needsReview": False,
    }
    assert payload["unplacedRosterHints"] == []
    assert payload["geminiUsage"]["usage"]["totalTokens"] == 1234


def test_roster_foul_without_a_row_is_returned_as_a_structured_hint(tmp_path: Path) -> None:
    sheet = sheet_payload()
    player(sheet, "blue", 14)["foul_marks"] = ["X"]
    app = create_app(
        settings=Settings(_env_file=None, internal_api_key=API_KEY),
        orchestrator=_build_mock_orchestrator(work_dir=tmp_path),
        protocol_parser=FakeProtocolParser(sheet),
    )
    with TestClient(app, headers={INTERNAL_API_KEY_HEADER: API_KEY}) as client:
        payload = client.post(URL, json=_body()).json()

    assert payload["unplacedRosterHints"] == [
        {
            "teamSide": "guest",
            "capColor": "blue",
            "capNumber": 14,
            "matchLineupId": str(lineup_id(2, 14)),
            "kind": "exclusion",
            "count": 1,
            "reason": (
                "Blue #14: 1 foul mark(s) of the roster have no timeline row "
                "(timeline none, roster 1 X)."
            ),
        }
    ]
    assert [issue["code"] for issue in payload["validation"]["issues"]] == [
        "PLAYER_FOUL_COUNT_MISMATCH"
    ]


def test_hint_and_data_uri_are_honored(client: TestClient, parser: FakeProtocolParser) -> None:
    uri = f"data:image/webp;base64,{image_base64('WEBP')}"

    response = client.post(URL, json=_body(imageBase64=uri, homeCapColorHint="blue"))

    assert response.status_code == 200
    assert response.json()["capColorMapping"]["source"] == "hint"
    assert response.json()["events"][1]["teamSide"] == "guest"
    assert parser.images[0].mime_type == "image/webp"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"imageBase64": "***"}, "not valid base64"),
        ({"imageBase64": base64.b64encode(b"no image").decode()}, "corrupt"),
        ({"imageBase64": base64.b64encode(image_bytes()[:200]).decode()}, "corrupt"),
        ({"imageMimeType": "image/png"}, "content is image/jpeg"),
    ],
)
def test_unusable_image_is_a_400(
    client: TestClient, parser: FakeProtocolParser, overrides: dict[str, Any], message: str
) -> None:
    response = client.post(URL, json=_body(**overrides))

    assert response.status_code == 400
    assert message in response.json()["detail"]
    assert parser.images == []


def test_oversized_image_is_a_400(
    client: TestClient, parser: FakeProtocolParser, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(protocol_image, "MAX_PROTOCOL_IMAGE_BYTES", 100)

    response = client.post(URL, json=_body())

    assert response.status_code == 400
    assert "exceeds" in response.json()["detail"]
    assert parser.images == []


def _unknown_sport() -> dict[str, Any]:
    snapshot = studio_payload()
    snapshot["sport"]["id"] = UNKNOWN_SPORT_ID
    return snapshot


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"studioSnapshot": _unknown_sport()}, UNKNOWN_SPORT_ID),
        ({"studioSnapshot": studio_payload(eventDefinitions=[])}, "at least 1 item"),
        ({"imageMimeType": "image/gif"}, "image/jpeg"),
        ({"homeCapColorHint": "red"}, "white"),
        ({"unexpected": 1}, "Extra inputs"),
    ],
)
def test_invalid_request_is_a_422_that_does_not_echo_the_image(
    client: TestClient, parser: FakeProtocolParser, overrides: dict[str, Any], message: str
) -> None:
    body = _body(**overrides)

    response = client.post(URL, json=body)

    assert response.status_code == 422
    assert message in response.text
    assert body["imageBase64"] not in response.text
    assert all(set(error) == {"type", "loc", "msg"} for error in response.json()["detail"])
    assert parser.images == []


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ProtocolExtractionError("Gemini returned an unusable protocol reading."), 502),
        (ProtocolParserUnavailableError("Gemini is temporarily unavailable."), 503),
    ],
)
def test_upstream_failures_map_to_502_and_503(
    tmp_path: Path, error: Exception, status: int
) -> None:
    app = create_app(
        settings=Settings(_env_file=None, internal_api_key=API_KEY),
        orchestrator=_build_mock_orchestrator(work_dir=tmp_path),
        protocol_parser=FakeProtocolParser(error=error),
    )
    with TestClient(app, headers={INTERNAL_API_KEY_HEADER: API_KEY}) as client:
        response = client.post(URL, json=_body())

    assert response.status_code == status
    assert response.json() == {"detail": str(error)}


def test_default_application_reports_an_unconfigured_gemini_key(tmp_path: Path) -> None:
    app = create_app(
        settings=Settings(_env_file=None, internal_api_key=API_KEY, gemini_api_key=""),
        orchestrator=_build_mock_orchestrator(work_dir=tmp_path),
    )
    with TestClient(app, headers={INTERNAL_API_KEY_HEADER: API_KEY}) as client:
        response = client.post(URL, json=_body())

    assert response.status_code == 503
    assert "GEMINI_API_KEY" in response.json()["detail"]
