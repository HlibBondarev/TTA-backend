"""Intake rejects unknown sports and custom (non-system) event definitions on every path."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests.support import SAMPLE_SNAPSHOT_PATH, load_sample_snapshot
from tests.test_orchestrator_and_api import _build_mock_orchestrator
from video_analyzer.api.app import create_app
from video_analyzer.config import Settings
from video_analyzer.schemas.request import AnalyzeJobRequest, MatchSnapshot
from video_analyzer.snapshot_source import SnapshotSourceError, fetch_snapshot, load_snapshot_file
from video_analyzer.sport import (
    UnsupportedSnapshotError,
    build_analysis_context,
    ensure_system_snapshot,
)

_CUSTOM_DEFINITION_ID = "11111111-2222-4333-8444-555555555555"
_UNKNOWN_SPORT_ID = "7a3f9c2b-8c4d-5e6f-9a0b-1c2d3e4f5a6b"
_API_KEY = "secret-test-key"


def _raw_sample() -> dict:
    return json.loads(SAMPLE_SNAPSHOT_PATH.read_text(encoding="utf-8"))


def _with_custom_definition(raw: dict) -> dict:
    custom = {
        "id": _CUSTOM_DEFINITION_ID,
        "name": "Goal",
        "shortName": "CG",
        "isPositive": True,
        "isShot": True,
        "score": 1,
    }
    raw["eventDefinitions"] = [*raw["eventDefinitions"], custom]
    return raw


def _with_unknown_sport(raw: dict) -> dict:
    # Same display names as the system sport: only the id may decide the profile.
    raw["sport"] = {"id": _UNKNOWN_SPORT_ID, "name": "Waterpolo", "shortName": "WP"}
    return raw


# ---------------------------------------------------------------------- shared validation


def test_sample_snapshot_is_a_system_snapshot() -> None:
    profile = ensure_system_snapshot(load_sample_snapshot())

    assert profile.key == "water_polo"


def test_custom_definition_is_rejected_naming_the_offending_id() -> None:
    snapshot = MatchSnapshot.model_validate(_with_custom_definition(_raw_sample()))

    with pytest.raises(UnsupportedSnapshotError, match=_CUSTOM_DEFINITION_ID):
        ensure_system_snapshot(snapshot)
    with pytest.raises(UnsupportedSnapshotError, match=_CUSTOM_DEFINITION_ID):
        build_analysis_context(snapshot)


def test_unknown_sport_id_is_rejected_even_with_water_polo_names() -> None:
    snapshot = MatchSnapshot.model_validate(_with_unknown_sport(_raw_sample()))

    with pytest.raises(UnsupportedSnapshotError, match=_UNKNOWN_SPORT_ID):
        ensure_system_snapshot(snapshot)


# ---------------------------------------------------------------------- API path


def _job_body(snapshot_raw: dict, video: Path) -> dict:
    sample = load_sample_snapshot()
    return {
        "jobId": "00000000-0000-4000-8000-000000000001",
        "matchId": str(sample.match.id),
        "trackedTeamId": str(sample.teams.tracked.id),
        "videoSource": {"kind": "local_path", "localPath": str(video)},
        "matchSnapshot": snapshot_raw,
    }


def test_job_request_model_rejects_a_custom_definition(tmp_path: Path) -> None:
    body = _job_body(_with_custom_definition(_raw_sample()), tmp_path / "match.mp4")

    with pytest.raises(ValidationError, match=_CUSTOM_DEFINITION_ID):
        AnalyzeJobRequest.model_validate(body)


@pytest.mark.parametrize(
    ("mutate", "offending_id"),
    [(_with_custom_definition, _CUSTOM_DEFINITION_ID), (_with_unknown_sport, _UNKNOWN_SPORT_ID)],
)
def test_api_returns_422_for_non_system_snapshots(
    tmp_path: Path, mutate, offending_id: str
) -> None:
    video = tmp_path / "match.mp4"
    video.write_bytes(b"dummy")
    settings = Settings(_env_file=None, internal_api_key=_API_KEY)
    app = create_app(settings=settings, orchestrator=_build_mock_orchestrator(work_dir=tmp_path))

    with TestClient(app) as client:
        response = client.post(
            "/v1/analysis/jobs",
            json=_job_body(mutate(_raw_sample()), video),
            headers={"X-Internal-Api-Key": _API_KEY},
        )

    assert response.status_code == 422
    assert offending_id in response.text


# ---------------------------------------------------------------------- file and endpoint paths


def test_snapshot_file_with_a_custom_definition_raises_snapshot_source_error(
    tmp_path: Path,
) -> None:
    path = tmp_path / "custom.json"
    path.write_text(json.dumps(_with_custom_definition(_raw_sample())), encoding="utf-8")

    with pytest.raises(SnapshotSourceError, match=_CUSTOM_DEFINITION_ID):
        load_snapshot_file(path)


def test_snapshot_file_with_an_unknown_sport_raises_snapshot_source_error(
    tmp_path: Path,
) -> None:
    path = tmp_path / "unknown_sport.json"
    path.write_text(json.dumps(_with_unknown_sport(_raw_sample())), encoding="utf-8")

    with pytest.raises(SnapshotSourceError, match=_UNKNOWN_SPORT_ID):
        load_snapshot_file(path)


def test_snapshot_endpoint_with_a_custom_definition_raises_snapshot_source_error() -> None:
    payload = _with_custom_definition(_raw_sample())
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    )

    with pytest.raises(SnapshotSourceError, match=_CUSTOM_DEFINITION_ID):
        fetch_snapshot(
            "http://tta.test",
            UUID("30000000-0000-0000-0000-000000000001"),
            UUID("aaaaaaaa-bbbb-cccc-dddd-000000000001"),
            client=client,
        )
