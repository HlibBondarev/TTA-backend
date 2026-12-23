"""Match Studio project, stitch and media endpoints with a fake FFmpeg (#277)."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import cv2
import httpx
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.protocol_support import FakeProtocolParser, lineup_id, studio_payload
from tests.studio_support import (
    HLG,
    FakeFFmpeg,
    TranscodeGate,
    source_file,
    video_probe,
    wait_for_stitch,
)
from tests.test_orchestrator_and_api import _build_mock_orchestrator
from video_analyzer.api.app import create_app
from video_analyzer.config import INTERNAL_API_KEY_HEADER, Settings
from video_analyzer.studio.errors import StudioLoupeBusyError
from video_analyzer.studio.loupe import StudioLoupe
from video_analyzer.studio.media_tokens import StudioMediaTokens
from video_analyzer.studio.project_store import (
    INTERRUPTED_STITCH_MESSAGE,
    PROJECT_FILENAME,
    StudioProjectStore,
)
from video_analyzer.studio.services import StudioServices, build_studio_services

API_KEY = "secret-test-key"
PROJECTS = "/v1/studio/projects"
FRONTEND = "http://localhost:5173"
DEPLOYED_FRONTEND = "https://tta-frontend.vercel.app"
REVIEW_VIDEO = bytes(range(256)) * 16


@pytest.fixture
def ffmpeg() -> FakeFFmpeg:
    return FakeFFmpeg()


@pytest.fixture
def make_app(tmp_path: Path, ffmpeg: FakeFFmpeg) -> Callable[..., FastAPI]:
    """Create applications that share one projects folder, optionally with other settings."""

    def create(**overrides: Any) -> FastAPI:
        settings = Settings(
            _env_file=None,
            internal_api_key=API_KEY,
            studio_projects_dir=str(tmp_path / "projects"),
            **overrides,
        )
        return create_app(
            settings=settings,
            orchestrator=_build_mock_orchestrator(work_dir=tmp_path),
            protocol_parser=FakeProtocolParser(),
            studio_services=build_studio_services(settings, ffmpeg),  # type: ignore[arg-type]
        )

    return create


def _run(app: FastAPI) -> TestClient:
    """Return a client whose ``with`` block starts and stops the service."""
    return TestClient(app, headers={INTERNAL_API_KEY_HEADER: API_KEY})


@pytest.fixture
def client(make_app: Callable[..., FastAPI]) -> Iterator[TestClient]:
    with _run(make_app()) as test_client:
        yield test_client


def _services(client: TestClient) -> StudioServices:
    return client.app.state.studio_services  # type: ignore[attr-defined]


def _store(client: TestClient) -> StudioProjectStore:
    return _services(client).store


def _clip(path: Path | str, period: int = 1, order: int = 0) -> dict[str, Any]:
    return {"periodNumber": period, "orderInPeriod": order, "localPath": str(path)}


def _create(client: TestClient, *clips: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    body = {"studioSnapshot": studio_payload(), "periodClips": list(clips)} | overrides
    response = client.post(PROJECTS, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _create_stitched(client: TestClient, folder: Path) -> str:
    """Create a project with two 10-second clips and a review video of known bytes."""
    clips = [_clip(source_file(folder, f"{n}-період.MOV"), n) for n in (1, 2)]
    project_id = _create(client, *clips)["projectId"]
    assert client.post(f"{PROJECTS}/{project_id}/stitch").status_code == 202
    state = wait_for_stitch(_store(client), UUID(project_id))
    assert state.status == "completed", state.error_message
    _review_video(client, project_id).write_bytes(REVIEW_VIDEO)
    return project_id


def _review_video(client: TestClient, project_id: str) -> Path:
    store = _store(client)
    path = store.review_video(store.get(UUID(project_id)))
    assert path is not None
    return path


def _without_key(client: TestClient) -> dict[str, str]:
    """Headers of a browser element, which cannot send the API key."""
    return {INTERNAL_API_KEY_HEADER: ""}


# --------------------------------------------------------------------- projects


def test_project_is_created_read_listed_and_deleted(client: TestClient) -> None:
    goalkeepers = {"1": {"homeGoalkeeperLineupId": str(lineup_id(1, 1))}}
    created = _create(
        client,
        _clip("D:/3-період(ч-2).MOV", 3, 1),
        _clip("D:/1-період.MOV", 1),
        goalkeepersByPeriod=goalkeepers,
        notes="Фінал",
    )
    url = f"{PROJECTS}/{created['projectId']}"

    assert (created["schemaVersion"], created["mode"]) == ("1.0", "dual_team")
    assert [clip["periodNumber"] for clip in created["periodClips"]] == [1, 3]
    assert created["stitchState"]["status"] == "not_started"
    assert client.get(url).json() == created
    (summary,) = client.get(PROJECTS).json()
    assert summary["projectId"] == created["projectId"]
    assert (summary["clipCount"], summary["hasProtocol"]) == (2, False)
    assert client.delete(url).status_code == 204
    assert client.get(url).status_code == 404
    assert client.get(PROJECTS).json() == []


def test_folder_with_source_clips_is_not_deleted(client: TestClient) -> None:
    project_id = _create(client)["projectId"]
    source = source_file(_store(client).project_dir(UUID(project_id)), "1-період.MOV")

    response = client.delete(f"{PROJECTS}/{project_id}")

    assert response.status_code == 409
    assert "1-період.MOV" in response.json()["detail"]
    assert source.is_file()


def test_list_starts_with_the_latest_change(client: TestClient) -> None:
    older, newer = (_create(client)["projectId"] for _ in range(2))
    client.patch(f"{PROJECTS}/{older}", json={"notes": "checked"})

    assert [item["projectId"] for item in client.get(PROJECTS).json()] == [older, newer]


def test_patch_changes_only_the_sent_fields(client: TestClient) -> None:
    created = _create(client, _clip("D:/1.MOV"), notes="old")

    patched = client.patch(f"{PROJECTS}/{created['projectId']}", json={"notes": None})

    assert patched.status_code == 200
    assert patched.json()["notes"] is None
    assert patched.json()["periodClips"] == created["periodClips"]


@pytest.mark.parametrize(
    ("change", "location"),
    [
        ({"periodClips": [_clip("a"), _clip("b")]}, ["body", "periodClips"]),
        ({"periodClips": [_clip("secret-path", period=0)]}, ["body", "periodClips", 0]),
        ({"mode": "triple_team"}, ["body", "mode"]),
        ({"projectId": str(uuid4())}, ["body", "projectId"]),
        # Only the merged project shows that this lineup is not enough for both teams.
        ({"studioSnapshot": studio_payload(guestLineup=[])}, ["body"]),
    ],
)
def test_invalid_change_is_a_compact_422(
    client: TestClient, change: dict[str, Any], location: list[Any]
) -> None:
    created = _create(client)
    url = f"{PROJECTS}/{created['projectId']}"

    response = client.patch(url, json=change)

    assert response.status_code == 422
    (error,) = response.json()["detail"]
    assert set(error) == {"type", "loc", "msg"}
    assert error["loc"][: len(location)] == location
    assert "secret-path" not in response.text
    assert client.get(url).json() == created


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", ""),
        ("PATCH", ""),
        ("DELETE", ""),
        ("POST", "/stitch"),
        ("DELETE", "/stitch"),
        ("POST", "/media-token"),
        ("GET", "/review-video"),
        ("GET", "/native-crop?videoTimeSec=0"),
    ],
)
def test_unknown_project_is_404(client: TestClient, method: str, path: str) -> None:
    unknown = uuid4()
    body = {} if method == "PATCH" else None

    response = client.request(method, f"{PROJECTS}/{unknown}{path}", json=body)

    assert response.status_code == 404
    assert str(unknown) in response.json()["detail"]


@pytest.mark.parametrize("project_id", ["not-a-uuid", "..%2F..%2Fsecret"])
def test_only_uuids_reach_the_store(client: TestClient, project_id: str) -> None:
    assert client.get(f"{PROJECTS}/{project_id}").status_code in {404, 422}


def test_damaged_project_is_a_clear_server_error(client: TestClient, tmp_path: Path) -> None:
    project_id = _create(client)["projectId"]
    (tmp_path / "projects" / project_id / PROJECT_FILENAME).write_text("{", encoding="utf-8")

    response = client.get(f"{PROJECTS}/{project_id}")

    assert response.status_code == 500
    assert "damaged" in response.json()["detail"]
    assert client.get(PROJECTS).json() == []


# --------------------------------------------------------------------- stitch


def test_stitch_runs_in_the_background_and_locks_the_project(
    client: TestClient, ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    gate = TranscodeGate(ffmpeg)
    project_id = _create(client, _clip(source_file(tmp_path, "1.MOV")))["projectId"]
    url = f"{PROJECTS}/{project_id}"

    started = client.post(f"{url}/stitch")

    assert started.status_code == 202
    assert started.json()["stitchState"]["status"] == "queued"
    assert gate.reached.wait(5)
    assert client.get(url).json()["stitchState"]["status"] == "processing"
    assert client.post(f"{url}/stitch").status_code == 409
    assert client.patch(url, json={"periodClips": []}).status_code == 409
    assert client.delete(url).status_code == 409
    assert client.patch(url, json={"notes": "still allowed"}).status_code == 200
    gate.opened.set()
    assert wait_for_stitch(_store(client), UUID(project_id)).status == "completed"
    state = client.get(url).json()["stitchState"]
    assert state["reviewVideoFilename"] == "match_review_1080p.mp4"
    assert state["segmentMap"]["totalDurationSec"] == 10.0


def test_changed_clips_mark_the_review_video_as_stale(client: TestClient, tmp_path: Path) -> None:
    project_id = _create_stitched(client, tmp_path)

    patched = client.patch(f"{PROJECTS}/{project_id}", json={"periodClips": []})

    assert patched.json()["stitchState"]["isStale"] is True
    assert client.get(PROJECTS).json()[0]["isStale"] is True


def test_stitch_without_clips_or_files_is_400(client: TestClient) -> None:
    empty = _create(client)["projectId"]
    unplugged = _create(client, _clip("X:/немає.MOV"))["projectId"]

    no_clips = client.post(f"{PROJECTS}/{empty}/stitch")
    no_file = client.post(f"{PROJECTS}/{unplugged}/stitch")

    assert (no_clips.status_code, no_file.status_code) == (400, 400)
    assert "X:/немає.MOV" in no_file.json()["detail"]


def test_stitch_can_be_cancelled_at_any_time(
    client: TestClient, ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    gate = TranscodeGate(ffmpeg)
    project_id = _create(client, _clip(source_file(tmp_path, "1.MOV")))["projectId"]
    url = f"{PROJECTS}/{project_id}"

    assert client.delete(f"{url}/stitch").status_code == 204
    client.post(f"{url}/stitch")
    assert gate.reached.wait(5)

    assert client.delete(f"{url}/stitch").status_code == 204
    assert client.get(url).json()["stitchState"]["status"] == "cancelled"


def test_stitch_of_the_cli_cannot_be_cancelled_by_the_service(client: TestClient) -> None:
    project_id = _create(client)["projectId"]
    _store(client).update(
        UUID(project_id), lambda project: project.with_stitch(status="processing")
    )

    response = client.delete(f"{PROJECTS}/{project_id}/stitch")

    assert response.status_code == 409
    assert "Another process" in response.json()["detail"]


def test_stopping_the_service_interrupts_a_stitch(
    make_app: Callable[..., FastAPI], ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    gate = TranscodeGate(ffmpeg)
    with _run(make_app()) as client:
        project_id = _create(client, _clip(source_file(tmp_path, "1.MOV")))["projectId"]
        client.post(f"{PROJECTS}/{project_id}/stitch")
        assert gate.reached.wait(5)

    with _run(make_app()) as restarted:
        state = restarted.get(f"{PROJECTS}/{project_id}").json()["stitchState"]

    assert (state["status"], state["errorMessage"]) == ("failed", INTERRUPTED_STITCH_MESSAGE)


# --------------------------------------------------------------------- authentication


@pytest.mark.parametrize("key", ["", "wrong-key", "ключ"])
def test_every_endpoint_needs_the_api_key(client: TestClient, tmp_path: Path, key: str) -> None:
    project_id = _create_stitched(client, tmp_path)
    token = client.post(f"{PROJECTS}/{project_id}/media-token").json()["token"]
    headers = {INTERNAL_API_KEY_HEADER: key.encode("utf-8")}
    project = f"{PROJECTS}/{project_id}"

    for method, url in (
        ("POST", PROJECTS),
        ("GET", PROJECTS),
        ("GET", project),
        ("PATCH", project),
        ("DELETE", project),
        ("POST", f"{project}/stitch"),
        ("DELETE", f"{project}/stitch"),
        ("POST", f"{project}/media-token"),
    ):
        # A media token opens the media of a project and nothing else.
        for params in ({}, {"token": token}):
            response = client.request(method, url, params=params, headers=headers)
            assert response.status_code == 401
    for path in ("review-video", "native-crop?videoTimeSec=0"):
        assert client.get(f"{project}/{path}", headers=headers).status_code == 401


def test_media_token_replaces_the_key_for_the_media_of_its_project(
    client: TestClient, tmp_path: Path
) -> None:
    project_id = _create_stitched(client, tmp_path)
    other_id = _create(client)["projectId"]
    minted = client.post(f"{PROJECTS}/{project_id}/media-token")
    no_key = _without_key(client)

    def get_media(project: str, path: str, token: str) -> int:
        url = f"{PROJECTS}/{project}/{path}"
        response = client.get(url, params={"token": token, "videoTimeSec": 1}, headers=no_key)
        return response.status_code

    assert minted.status_code == 200
    assert set(minted.json()) == {"token", "expiresAt"}
    token = minted.json()["token"]
    assert API_KEY not in token
    expired = StudioMediaTokens(API_KEY, 60, clock=lambda: time.time() - 120).mint(UUID(project_id))
    for path in ("review-video", "native-crop"):
        assert get_media(project_id, path, token) == 200
        assert get_media(other_id, path, token) == 401
        assert get_media(project_id, path, expired.token) == 401
        assert get_media(project_id, path, f"{token}x") == 401


# --------------------------------------------------------------------- review video


@pytest.mark.parametrize(
    ("requested", "content_range", "expected"),
    [
        ("bytes=0-1023", "bytes 0-1023/4096", REVIEW_VIDEO[:1024]),
        ("bytes=4000-", "bytes 4000-4095/4096", REVIEW_VIDEO[4000:]),
        ("bytes=-96", "bytes 4000-4095/4096", REVIEW_VIDEO[-96:]),
    ],
)
def test_review_video_is_seekable(
    client: TestClient, tmp_path: Path, requested: str, content_range: str, expected: bytes
) -> None:
    project_id = _create_stitched(client, tmp_path)

    response = client.get(f"{PROJECTS}/{project_id}/review-video", headers={"Range": requested})

    assert response.status_code == 206
    assert response.headers["Content-Range"] == content_range
    assert response.headers["Content-Type"] == "video/mp4"
    assert response.headers["Content-Length"] == str(len(expected))
    assert response.content == expected


def test_whole_review_video_and_impossible_ranges(client: TestClient, tmp_path: Path) -> None:
    url = f"{PROJECTS}/{_create_stitched(client, tmp_path)}/review-video"

    whole = client.get(url)
    outside = client.get(url, headers={"Range": "bytes=4096-5000"})

    assert (whole.status_code, whole.content) == (200, REVIEW_VIDEO)
    assert whole.headers["Accept-Ranges"] == "bytes"
    assert whole.headers["Cache-Control"] == "private, no-cache"
    assert outside.status_code == 416
    assert outside.headers["Content-Range"] == "bytes */4096"


def test_review_video_must_have_been_stitched(client: TestClient, tmp_path: Path) -> None:
    fresh = _create(client)["projectId"]
    stitched = _create_stitched(client, tmp_path)
    _review_video(client, stitched).unlink()

    for url in (
        f"{PROJECTS}/{fresh}/review-video",
        f"{PROJECTS}/{fresh}/native-crop?videoTimeSec=0",
        f"{PROJECTS}/{stitched}/review-video",
    ):
        response = client.get(url)
        assert response.status_code == 404
        assert "stitch its clips first" in response.json()["detail"]


# --------------------------------------------------------------------- native crop


def _get_crop(client: TestClient, project_id: str, **params: Any) -> httpx.Response:
    return client.get(f"{PROJECTS}/{project_id}/native-crop", params=params)


def test_native_crop_is_an_image_with_its_origin_in_the_headers(
    client: TestClient, ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    ffmpeg.probes["2-період.MOV"] = video_probe(color_transfer=HLG)
    project_id = _create_stitched(client, tmp_path)

    response = _get_crop(client, project_id, videoTimeSec=12.5, x=0.4, y=0.4, w=0.2, h=0.2)

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "image/jpeg"
    assert response.headers["X-Studio-Source-Offset-Sec"] == "2.500"
    assert response.headers["X-Studio-Period-Number"] == "2"
    assert response.headers["X-Studio-Native-Crop-Rect"] == "1536,864,768,432"
    image = cv2.imdecode(np.frombuffer(response.content, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert image.shape == (432, 768, 3)
    assert ffmpeg.crops[-1]["color_transfer"] == HLG


def test_native_crop_defaults_to_the_whole_frame_and_supports_png(
    client: TestClient, tmp_path: Path
) -> None:
    project_id = _create_stitched(client, tmp_path)

    response = _get_crop(client, project_id, videoTimeSec=0, format="png", maxOutputSize=640)

    assert response.headers["Content-Type"] == "image/png"
    assert response.headers["X-Studio-Native-Crop-Rect"] == "0,0,3840,2160"
    image = cv2.imdecode(np.frombuffer(response.content, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert image.shape == (360, 640, 3)


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"videoTimeSec": -1},
        {"videoTimeSec": "nan"},
        {"videoTimeSec": 1, "w": 0},
        {"videoTimeSec": 1, "maxOutputSize": 4096},
        {"videoTimeSec": 1, "format": "gif"},
        {"videoTimeSec": 1, "quality": 10},
    ],
)
def test_invalid_crop_parameters_are_422(
    client: TestClient, tmp_path: Path, params: dict[str, Any]
) -> None:
    project_id = _create_stitched(client, tmp_path)

    assert _get_crop(client, project_id, **params).status_code == 422


def test_crop_failures_have_clear_status_codes(
    client: TestClient, ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    project_id = _create_stitched(client, tmp_path)

    too_late = _get_crop(client, project_id, videoTimeSec=21)
    ffmpeg.frames = [RuntimeError("corrupt stream")]
    undecodable = _get_crop(client, project_id, videoTimeSec=1)
    (tmp_path / "2-період.MOV").unlink()
    unplugged = _get_crop(client, project_id, videoTimeSec=15)

    assert too_late.status_code == 400
    assert "between 0 and 20.000" in too_late.json()["detail"]
    assert undecodable.status_code == 500
    assert "corrupt stream" in undecodable.json()["detail"]
    assert unplugged.status_code == 404
    assert "2-період.MOV" in unplugged.json()["detail"]


def test_too_many_crops_at_once_are_503(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = _create_stitched(client, tmp_path)

    def refuse(*_: object) -> None:
        raise StudioLoupeBusyError("Too many native crops at once; retry in a moment.")

    monkeypatch.setattr(StudioLoupe, "crop", refuse)

    response = _get_crop(client, project_id, videoTimeSec=1)

    assert response.status_code == 503
    assert "retry in a moment" in response.json()["detail"]


# --------------------------------------------------------------------- CORS


def _preflight(client: TestClient, origin: str, method: str) -> httpx.Response:
    return client.options(
        PROJECTS,
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": f"content-type,{INTERNAL_API_KEY_HEADER},range",
        },
    )


def test_without_configured_origins_there_is_no_cors(client: TestClient) -> None:
    assert _preflight(client, FRONTEND, "POST").status_code == 405
    response = client.get(PROJECTS, headers={"Origin": FRONTEND})
    assert "Access-Control-Allow-Origin" not in response.headers


@pytest.fixture
def cors_client(make_app: Callable[..., FastAPI]) -> Iterator[TestClient]:
    origins = f"{FRONTEND},{DEPLOYED_FRONTEND}:443"
    with _run(make_app(studio_allowed_origins=origins)) as test_client:
        yield test_client


@pytest.mark.parametrize("origin", [FRONTEND, DEPLOYED_FRONTEND])
@pytest.mark.parametrize("method", ["GET", "POST", "PATCH", "DELETE"])
def test_configured_origin_may_use_every_method(
    cors_client: TestClient, origin: str, method: str
) -> None:
    preflight = _preflight(cors_client, origin, method)

    assert preflight.status_code == 200
    assert preflight.headers["Access-Control-Allow-Origin"] == origin
    assert "Access-Control-Allow-Credentials" not in preflight.headers


def test_browser_code_can_read_the_media_headers(cors_client: TestClient, tmp_path: Path) -> None:
    project_id = _create_stitched(cors_client, tmp_path)

    video = cors_client.get(
        f"{PROJECTS}/{project_id}/review-video", headers={"Origin": FRONTEND, "Range": "bytes=0-9"}
    )

    assert video.status_code == 206
    exposed = {name.strip() for name in video.headers["Access-Control-Expose-Headers"].split(",")}
    assert exposed == {
        "Content-Range",
        "Accept-Ranges",
        "Content-Length",
        "X-Studio-Source-Offset-Sec",
        "X-Studio-Period-Number",
        "X-Studio-Native-Crop-Rect",
    }


@pytest.mark.parametrize("origin", ["https://evil.test", "http://localhost:5174", "null"])
def test_other_origins_are_refused(cors_client: TestClient, origin: str) -> None:
    response = cors_client.get(PROJECTS, headers={"Origin": origin})

    assert _preflight(cors_client, origin, "GET").status_code == 400
    assert "Access-Control-Allow-Origin" not in response.headers
