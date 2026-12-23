"""Analysis, draft, re-attribution and crop sheet endpoints of Match Studio (#279)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import cv2
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.protocol_support import FakeProtocolParser, lineup_id
from tests.studio_analysis_support import GEMINI_KEY, app_settings, presence, protocol_of
from tests.studio_support import make_clip, source_file
from tests.studio_workspace import FakeStudio, VisionGate
from tests.test_orchestrator_and_api import _build_mock_orchestrator
from video_analyzer.api.app import create_app
from video_analyzer.config import INTERNAL_API_KEY_HEADER, Settings
from video_analyzer.studio.draft_models import StudioAnalysisDraft
from video_analyzer.studio.project_store import INTERRUPTED_ANALYSIS_MESSAGE
from video_analyzer.studio.services import StudioServices, build_studio_services

PROJECTS = "/v1/studio/projects"
KEY = {INTERNAL_API_KEY_HEADER: "secret-test-key"}
BENCH_SEVEN = [
    presence(lineup_id(1, number), 0.0, 600.0).model_dump(mode="json", by_alias=True)
    for number in range(1, 7)
]


def _app(tmp_path: Path, settings: Settings, services: StudioServices) -> FastAPI:
    return create_app(
        settings=settings,
        orchestrator=_build_mock_orchestrator(work_dir=tmp_path),
        protocol_parser=FakeProtocolParser(),
        studio_services=services,
    )


@pytest.fixture
def studio(analysed_studio: tuple[FakeStudio, UUID]) -> FakeStudio:
    return analysed_studio[0]


@pytest.fixture
def client(tmp_path: Path, studio: FakeStudio) -> Iterator[TestClient]:
    with TestClient(_app(tmp_path, studio.settings, studio.services()), headers=KEY) as client:
        yield client


@pytest.fixture
def analysed(analysed_studio: tuple[FakeStudio, UUID]) -> str:
    """The URL of a project with a finished draft."""
    return f"{PROJECTS}/{analysed_studio[1]}"


def _sheet_url(url: str, draft: dict[str, Any], side: str = "home") -> str:
    event = next(event for event in draft["events"] if event["teamSide"] == side)
    return f"{url}/events/{event['id']}/crop-sheet"


# --------------------------------------------------------------------- the usual way


def test_a_project_is_analysed_and_its_draft_is_served(
    client: TestClient, studio: FakeStudio
) -> None:
    project_id = studio.add_project()
    url = f"{PROJECTS}/{project_id}"

    queued = client.post(f"{url}/analyze", json={"homeCapColorHint": "white"})
    studio.wait(project_id)
    response = client.get(f"{url}/draft")

    assert queued.status_code == 202
    state = queued.json()["analysisState"]
    assert (state["status"], state["progressPercent"], state["hasDraft"]) == ("queued", 0, False)
    assert client.get(url).json()["analysisState"]["status"] == "completed"
    assert client.get(PROJECTS).json()[0]["hasDraft"] is True
    assert response.status_code == 200
    body = response.json()
    assert (body["projectId"], body["revision"], body["mode"]) == (str(project_id), 1, "dual_team")
    assert body["capColors"] == {
        "homeCapColor": "white",
        "guestCapColor": "blue",
        "source": "hint",
    }
    home, guest = body["events"]
    assert (home["teamSide"], home["matchLineupId"]) == ("home", str(lineup_id(1, 7)))
    assert (guest["teamSide"], guest["matchLineupId"]) == ("guest", str(lineup_id(2, 5)))
    assert StudioAnalysisDraft.model_validate(body) == studio.analyses.draft(project_id)


def test_the_options_of_an_analysis_are_applied(client: TestClient, studio: FakeStudio) -> None:
    project_id = studio.add_project()
    options = {"skipPass2": True, "homeCapColorHint": "blue", "period1HomeDefendedSide": "left"}

    assert client.post(f"{PROJECTS}/{project_id}/analyze", json=options).status_code == 202

    studio.wait(project_id)
    draft = client.get(f"{PROJECTS}/{project_id}/draft").json()
    assert draft["capColors"]["homeCapColor"] == "blue"
    assert draft["events"][0]["matchLineupId"] is None
    assert studio.resolver.calls == []


def test_a_reattribution_saves_the_players_and_returns_the_draft(
    client: TestClient, studio: FakeStudio, analysed: str
) -> None:
    benched = client.post(f"{analysed}/reattribute", json={"presences": BENCH_SEVEN})
    unchanged = client.post(f"{analysed}/reattribute")
    studio.resolver.caps["white"] = 4
    rescanned = client.post(f"{analysed}/reattribute", json={"rescanUnresolvedCrops": True})

    assert [response.status_code for response in (benched, unchanged, rescanned)] == [200] * 3
    assert benched.json()["events"][0]["matchLineupId"] is None
    assert unchanged.json()["events"][0]["matchLineupId"] is None
    assert rescanned.json()["events"][0]["matchLineupId"] == str(lineup_id(1, 4))
    assert rescanned.json()["revision"] == 4
    assert client.get(f"{analysed}/draft").json() == rescanned.json()
    assert client.get(analysed).json()["presences"] == BENCH_SEVEN


def test_captains_are_part_of_the_project(client: TestClient, analysed: str) -> None:
    captain, keeper = str(lineup_id(1, 6)), str(lineup_id(2, 13))
    keepers = {"1": {"homeGoalkeeperLineupId": None, "guestGoalkeeperLineupId": keeper}}

    response = client.post(
        f"{analysed}/reattribute",
        json={"homeCaptainLineupId": captain, "goalkeepersByPeriod": keepers},
    )
    patched = client.patch(analysed, json={"homeCaptainLineupId": None})

    assert response.status_code == 200
    assert patched.json()["homeCaptainLineupId"] is None
    assert patched.json()["goalkeepersByPeriod"] == keepers


# --------------------------------------------------------------------- crop sheets


def test_a_crop_sheet_is_an_image_for_the_browser(client: TestClient, analysed: str) -> None:
    sheet = _sheet_url(analysed, client.get(f"{analysed}/draft").json())
    token = client.post(f"{analysed}/media-token").json()["token"]
    no_key = {INTERNAL_API_KEY_HEADER: ""}

    with_key = client.get(sheet)
    with_token = client.get(sheet, params={"token": token}, headers=no_key)

    assert (with_key.status_code, with_token.status_code) == (200, 200)
    assert with_key.headers["content-type"] == "image/jpeg"
    assert with_key.headers["cache-control"] == "private, no-cache"
    assert with_token.content == with_key.content
    image = cv2.imdecode(np.frombuffer(with_key.content, np.uint8), cv2.IMREAD_COLOR)
    assert image.shape[0] % 256 == 0


def test_a_crop_sheet_needs_the_key_or_a_token_of_the_project(
    client: TestClient, studio: FakeStudio, analysed: str
) -> None:
    sheet = _sheet_url(analysed, client.get(f"{analysed}/draft").json())
    other = f"{PROJECTS}/{studio.add_project()}"
    foreign = client.post(f"{other}/media-token").json()["token"]
    no_key = {INTERNAL_API_KEY_HEADER: ""}

    for params in ({}, {"token": "nonsense"}, {"token": foreign}):
        assert client.get(sheet, params=params, headers=no_key).status_code == 401


def test_missing_crop_sheets_are_not_found(client: TestClient, analysed: str) -> None:
    sheet = _sheet_url(analysed, client.get(f"{analysed}/draft").json())

    assert client.get(sheet, params={"retry": True}).status_code == 404
    assert client.get(f"{analysed}/events/{uuid4()}/crop-sheet").status_code == 404
    assert client.get(f"{PROJECTS}/{uuid4()}/events/{uuid4()}/crop-sheet").status_code == 404
    for name in ("analysis_evidence", "..%2F..%2Fstudio_project.json", "x"):
        response = client.get(f"{analysed}/events/{name}/crop-sheet")
        assert response.status_code in (404, 422)


# --------------------------------------------------------------------- access and errors


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "analyze"), ("DELETE", "analyze"), ("GET", "draft"), ("POST", "reattribute")],
)
def test_every_endpoint_needs_the_key_and_a_project(
    client: TestClient, analysed: str, method: str, path: str
) -> None:
    token = client.post(f"{analysed}/media-token").json()["token"]
    before = client.get(f"{analysed}/draft").json()

    for headers in ({INTERNAL_API_KEY_HEADER: ""}, {INTERNAL_API_KEY_HEADER: "wrong"}):
        url = f"{analysed}/{path}"
        denied = client.request(method, url, params={"token": token}, headers=headers)
        assert denied.status_code == 401

    assert client.request(method, f"{PROJECTS}/{uuid4()}/{path}").status_code == 404
    assert client.request(method, f"{PROJECTS}/no-uuid/{path}").status_code == 422
    assert client.get(f"{analysed}/draft").json() == before


def test_a_project_without_a_draft_or_a_video(client: TestClient, studio: FakeStudio) -> None:
    project_id = studio.add_project()
    studio.store.update(project_id, lambda project: project.with_stitch(segment_map=None))
    url = f"{PROJECTS}/{project_id}"

    assert client.get(f"{url}/draft").status_code == 404
    assert client.post(f"{url}/reattribute").status_code == 404
    response = client.post(f"{url}/analyze")

    assert response.status_code == 409
    assert "stitch its clips first" in response.json()["detail"]
    assert client.delete(f"{url}/analyze").status_code == 204


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("analyze", {"homeCapColorHint": "red"}),
        ("analyze", {"unknown": 1}),
        ("reattribute", {"presences": [{"id": "x"}]}),
        ("reattribute", {"homeCaptainLineupId": str(lineup_id(2, 5))}),
        ("reattribute", {"rescan": True}),
    ],
)
def test_unusable_requests_change_nothing(
    client: TestClient, analysed: str, path: str, body: dict[str, Any]
) -> None:
    before = client.get(analysed).json()

    response = client.post(f"{analysed}/{path}", json=body)

    assert response.status_code == 422
    assert client.get(analysed).json() == before
    assert client.get(f"{analysed}/draft").json()["revision"] == 1


def test_a_draft_that_does_not_fit_any_more_is_a_conflict(
    client: TestClient, analysed: str
) -> None:
    change = {"mode": "single_team", "singleTeamSide": "home"}
    assert client.patch(analysed, json=change).json()["analysisState"]["isStale"] is True

    response = client.post(f"{analysed}/reattribute")

    assert response.status_code == 409
    assert "analyze the project again" in response.json()["detail"]


def test_a_missing_api_key_is_explained(tmp_path: Path, studio: FakeStudio) -> None:
    project_id = studio.add_project()
    settings = app_settings(
        studio_projects_dir=studio.settings.studio_projects_dir, gemini_api_key=""
    )
    services = build_studio_services(settings, studio.ffmpeg)  # type: ignore[arg-type]

    with TestClient(_app(tmp_path, settings, services), headers=KEY) as client:
        response = client.post(f"{PROJECTS}/{project_id}/analyze")

    assert response.status_code == 503
    assert "GEMINI_API_KEY" in response.json()["detail"]
    assert studio.store.get(project_id).analysis_state.status == "not_started"


def test_a_failure_never_shows_the_api_key(client: TestClient, studio: FakeStudio) -> None:
    studio.vision.error = RuntimeError(f"https://api/?key={GEMINI_KEY} was refused")
    project_id = studio.add_project()

    client.post(f"{PROJECTS}/{project_id}/analyze")
    studio.wait(project_id)

    project = client.get(f"{PROJECTS}/{project_id}")
    assert project.json()["analysisState"]["status"] == "failed"
    assert "was refused" in project.json()["analysisState"]["errorMessage"]
    assert GEMINI_KEY not in project.text


# --------------------------------------------------------------------- one thing at a time


def test_an_active_analysis_locks_the_project_until_it_is_cancelled(
    client: TestClient, studio: FakeStudio, tmp_path: Path
) -> None:
    clip = make_clip(source_file(tmp_path / "clips", "a.mov"))
    url = f"{PROJECTS}/{studio.add_project(clips=[clip])}"
    gate = VisionGate(studio)
    client.post(f"{url}/analyze")
    gate.wait_until_reached()

    conflicts = [
        client.post(f"{url}/analyze"),
        client.post(f"{url}/stitch"),
        client.post(f"{url}/reattribute"),
        client.delete(url),
    ]
    allowed = client.patch(url, json={"notes": "allowed"})
    gate.open_when_cancelled()
    cancelled = client.delete(f"{url}/analyze")

    assert [response.status_code for response in conflicts] == [409] * 4
    assert allowed.status_code == 200
    assert cancelled.status_code == 204
    state = client.get(url).json()["analysisState"]
    assert (state["status"], state["hasDraft"]) == ("cancelled", False)
    assert client.delete(url).status_code == 204


def test_stopping_the_service_interrupts_the_analysis(tmp_path: Path, studio: FakeStudio) -> None:
    project_id = studio.add_project()
    gate = VisionGate(studio)

    with TestClient(_app(tmp_path, studio.settings, studio.services()), headers=KEY) as client:
        client.post(f"{PROJECTS}/{project_id}/analyze")
        gate.wait_until_reached()
        gate.open_when_cancelled()

    state = studio.store.get(project_id).analysis_state
    assert (state.status, state.error_message) == ("failed", INTERRUPTED_ANALYSIS_MESSAGE)


def test_a_new_protocol_marks_the_draft_as_stale(client: TestClient, analysed: str) -> None:
    protocol = protocol_of([(1, "7:10", "white", 2, "Г")]).model_dump(mode="json", by_alias=True)

    patched = client.patch(analysed, json={"protocol": protocol})

    assert patched.json()["analysisState"]["isStale"] is True
    assert client.get(f"{analysed}/draft").status_code == 200


def test_deleting_a_project_deletes_its_draft(
    client: TestClient, studio: FakeStudio, analysed: str
) -> None:
    project_id = UUID(analysed.rpartition("/")[2])
    folder = studio.store.project_dir(project_id)

    assert client.delete(analysed).status_code == 204

    assert not folder.exists()
    assert client.get(f"{analysed}/draft").status_code == 404
