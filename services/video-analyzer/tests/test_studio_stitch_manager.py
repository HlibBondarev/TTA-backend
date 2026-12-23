"""Background stitches: queueing, cancellation, failures and shutdown (#277)."""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from tests.studio_support import (
    FakeFFmpeg,
    TranscodeGate,
    create_request,
    make_clip,
    source_file,
    video_probe,
    wait_for_stitch,
)
from video_analyzer.studio.errors import (
    StudioNoClipsError,
    StudioProjectBusyError,
    StudioProjectNotFoundError,
    StudioProjectStorageError,
    StudioSourceMissingError,
)
from video_analyzer.studio.project_models import StudioProject, StudioProjectPatchRequest
from video_analyzer.studio.project_store import (
    INTERRUPTED_STITCH_MESSAGE,
    REVIEW_VIDEO_FILENAME,
    STITCH_TMP_DIRNAME,
    ProjectChange,
    StudioProjectStore,
)
from video_analyzer.studio.stitch_manager import StudioStitchManager
from video_analyzer.studio.stitcher import StudioStitcher


@pytest.fixture
def ffmpeg() -> FakeFFmpeg:
    return FakeFFmpeg()


@pytest.fixture
def store(tmp_path: Path) -> StudioProjectStore:
    return StudioProjectStore(tmp_path / "projects")


@pytest.fixture
def manager(store: StudioProjectStore, ffmpeg: FakeFFmpeg) -> Iterator[StudioStitchManager]:
    manager = StudioStitchManager(store, StudioStitcher(ffmpeg))  # type: ignore[arg-type]
    yield manager
    manager.shutdown()


def _new_project(store: StudioProjectStore, folder: Path, name: str = "1-період.MOV") -> UUID:
    clip = make_clip(source_file(folder, name))
    return store.create(create_request([clip])).project_id


def test_stitch_is_queued_and_completed_in_the_background(
    manager: StudioStitchManager, store: StudioProjectStore, ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    ffmpeg.probes["1-період.MOV"] = video_probe(duration_sec=12.0, color_transfer="smpte2084")
    project_id = _new_project(store, tmp_path)

    queued = manager.start(project_id).stitch_state
    state = wait_for_stitch(store, project_id)

    assert (queued.status, queued.stage, queued.progress_percent) == ("queued", "queued", 0)
    assert (state.status, state.stage, state.progress_percent) == ("completed", "completed", 100)
    assert state.review_video_filename == REVIEW_VIDEO_FILENAME
    assert state.review_video_probe is not None
    assert state.segment_map is not None
    assert state.started_at is not None
    assert state.completed_at is not None
    assert state.started_at <= state.completed_at
    assert (state.error_message, state.is_stale) == (None, False)
    (clip,) = store.get(project_id).period_clips
    assert clip.probe is not None
    assert (clip.probe.duration_sec, clip.probe.color_transfer) == (12.0, "smpte2084")
    assert store.review_video_path(project_id).is_file()


def test_project_is_locked_while_it_is_stitched(
    manager: StudioStitchManager, store: StudioProjectStore, ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    gate = TranscodeGate(ffmpeg)
    project_id = _new_project(store, tmp_path)
    clips_patch = StudioProjectPatchRequest(period_clips=[])
    manager.start(project_id)
    assert gate.reached.wait(5)

    assert store.get(project_id).stitch_state.stage == "transcoding 1/1"
    with pytest.raises(StudioProjectBusyError, match="already being stitched"):
        manager.start(project_id)
    with pytest.raises(StudioProjectBusyError):
        store.patch(project_id, clips_patch)
    with pytest.raises(StudioProjectBusyError):
        store.delete(project_id)
    store.patch(project_id, StudioProjectPatchRequest(notes="written during the stitch"))
    gate.opened.set()

    assert wait_for_stitch(store, project_id).status == "completed"
    assert store.get(project_id).notes == "written during the stitch"


def test_stitch_needs_clips_and_their_files(
    manager: StudioStitchManager, store: StudioProjectStore
) -> None:
    empty = store.create(create_request()).project_id
    unplugged = store.create(create_request([make_clip("X:/немає.MOV")])).project_id
    unknown = uuid4()

    with pytest.raises(StudioNoClipsError):
        manager.start(empty)
    with pytest.raises(StudioSourceMissingError, match="немає.MOV"):
        manager.start(unplugged)
    with pytest.raises(StudioProjectNotFoundError):
        manager.start(unknown)

    assert store.get(unplugged).stitch_state.status == "not_started"


def test_running_stitch_can_be_cancelled_and_started_again(
    manager: StudioStitchManager, store: StudioProjectStore, ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    gate = TranscodeGate(ffmpeg)
    project_id = _new_project(store, tmp_path)
    manager.start(project_id)
    assert gate.reached.wait(5)

    manager.cancel(project_id)

    state = store.get(project_id).stitch_state
    assert (state.status, state.stage, state.error_message) == ("cancelled", "cancelled", None)
    assert not (store.project_dir(project_id) / STITCH_TMP_DIRNAME).exists()
    gate.opened.set()
    manager.start(project_id)
    assert wait_for_stitch(store, project_id).status == "completed"


def test_only_one_stitch_runs_and_a_queued_one_can_be_cancelled(
    manager: StudioStitchManager, store: StudioProjectStore, ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    gate = TranscodeGate(ffmpeg)
    running, cancelled, waiting = (
        _new_project(store, tmp_path, name) for name in ("a.MOV", "b.MOV", "c.MOV")
    )
    for project_id in (running, cancelled, waiting):
        manager.start(project_id)
    assert gate.reached.wait(5)

    manager.cancel(cancelled)

    assert store.get(cancelled).stitch_state.status == "cancelled"
    assert store.get(waiting).stitch_state.status == "queued"
    gate.opened.set()
    assert wait_for_stitch(store, waiting).status == "completed"
    assert wait_for_stitch(store, running).status == "completed"
    assert [name for name, _ in ffmpeg.transcodes] == ["a.MOV", "c.MOV"]


def test_cancelling_an_idle_project_changes_nothing(
    manager: StudioStitchManager, store: StudioProjectStore, tmp_path: Path
) -> None:
    project_id, unknown = _new_project(store, tmp_path), uuid4()
    before = store.get(project_id)

    manager.cancel(project_id)

    assert store.get(project_id) == before
    with pytest.raises(StudioProjectNotFoundError):
        manager.cancel(unknown)


@pytest.mark.parametrize("error", [RuntimeError("all encoders failed"), OSError("disk is full")])
def test_failed_stitch_reports_its_reason_and_keeps_the_old_video(
    manager: StudioStitchManager,
    store: StudioProjectStore,
    ffmpeg: FakeFFmpeg,
    tmp_path: Path,
    error: Exception,
) -> None:
    project_id = _new_project(store, tmp_path)
    manager.start(project_id)
    finished = wait_for_stitch(store, project_id)

    def fail(_: threading.Event) -> None:
        raise error

    ffmpeg.before_transcode = fail
    manager.start(project_id)
    state = wait_for_stitch(store, project_id)

    assert (state.status, state.error_message) == ("failed", str(error))
    assert state.segment_map == finished.segment_map
    assert state.review_video_filename == REVIEW_VIDEO_FILENAME
    assert store.review_video_path(project_id).is_file()


def test_shutdown_marks_running_and_queued_stitches_as_interrupted(
    manager: StudioStitchManager, store: StudioProjectStore, ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    gate = TranscodeGate(ffmpeg)
    projects = [_new_project(store, tmp_path, name) for name in ("a.MOV", "b.MOV")]
    for project_id in projects:
        manager.start(project_id)
    assert gate.reached.wait(5)

    manager.shutdown()

    for project_id in projects:
        state = store.get(project_id).stitch_state
        assert (state.status, state.error_message) == ("failed", INTERRUPTED_STITCH_MESSAGE)
    assert ffmpeg.transcodes == []
    with pytest.raises(StudioProjectBusyError, match="shutting down"):
        manager.start(projects[0])


class _FlakyStore(StudioProjectStore):
    """Fails to save chosen updates, counted from the start of the stitch."""

    def __init__(self, root: Path, failing_updates: range) -> None:
        super().__init__(root)
        self._failing_updates = failing_updates
        self._updates = 0

    def update(self, project_id: UUID, change: ProjectChange) -> StudioProject:
        self._updates += 1
        if self._updates in self._failing_updates:
            raise StudioProjectStorageError("The drive is busy.")
        return super().update(project_id, change)


def test_lost_progress_update_does_not_stop_a_long_stitch(
    ffmpeg: FakeFFmpeg, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Updates: 1 queued, 2 processing, 3 "probing".
    store = _FlakyStore(tmp_path / "projects", range(3, 4))
    manager = StudioStitchManager(store, StudioStitcher(ffmpeg))  # type: ignore[arg-type]
    project_id = _new_project(store, tmp_path)

    with caplog.at_level(logging.WARNING):
        manager.start(project_id)
        state = wait_for_stitch(store, project_id)
    manager.shutdown()

    assert state.status == "completed"
    assert "was not saved: The drive is busy." in caplog.text


def test_unsaved_outcome_is_logged_and_repaired_by_the_next_start(
    ffmpeg: FakeFFmpeg, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = _FlakyStore(tmp_path / "projects", range(3, 100))
    manager = StudioStitchManager(store, StudioStitcher(ffmpeg))  # type: ignore[arg-type]
    project_id = _new_project(store, tmp_path)

    with caplog.at_level(logging.ERROR):
        manager.start(project_id)
        manager.shutdown()

    assert "outcome" in caplog.text
    assert store.get(project_id).stitch_state.status in {"queued", "processing"}
    recovered = StudioProjectStore(tmp_path / "projects").get(project_id)
    assert recovered.stitch_state.error_message == INTERRUPTED_STITCH_MESSAGE
