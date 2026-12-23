"""Background stitches: queueing, cancellation, failures and shutdown (#277)."""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from tests.studio_support import (
    FakeFFmpeg,
    OtherThread,
    TranscodeGate,
    create_request,
    link_folder,
    make_clip,
    source_file,
    video_probe,
    wait_for_stitch,
    wait_until_stopped,
)
from video_analyzer.studio import job_manager as job_manager_module
from video_analyzer.studio.errors import (
    StudioNoClipsError,
    StudioProjectBusyError,
    StudioProjectNotFoundError,
    StudioProjectStorageError,
    StudioSourceMissingError,
)
from video_analyzer.studio.project_files import ANALYSIS_TMP_DIRNAME
from video_analyzer.studio.project_models import StudioProject, StudioProjectPatchRequest
from video_analyzer.studio.project_store import (
    INTERRUPTED_STITCH_MESSAGE,
    PROJECT_FILENAME,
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


def _review_text(store: StudioProjectStore, project_id: UUID) -> str:
    path = store.review_video(store.get(project_id))
    assert path is not None
    return path.read_text(encoding="utf-8")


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
    assert _review_text(store, project_id) == "1-період.MOV;"
    wait_until_stopped(manager, project_id)
    assert not store.stitch_tmp_dir(project_id).exists()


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


@pytest.mark.parametrize("name", [STITCH_TMP_DIRNAME, f"{ANALYSIS_TMP_DIRNAME}/кліпи"])
def test_stitch_never_deletes_its_own_sources(
    manager: StudioStitchManager, store: StudioProjectStore, name: str
) -> None:
    project_id = store.create(create_request()).project_id
    clip = source_file(store.project_dir(project_id) / name, "a.MOV")
    store.patch(project_id, StudioProjectPatchRequest(period_clips=[make_clip(clip)]))

    with pytest.raises(StudioProjectBusyError, match="temp folder of the service: .*a.MOV"):
        manager.start(project_id)

    assert clip.is_file()
    assert store.get(project_id).stitch_state.status == "not_started"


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
    assert not store.stitch_tmp_dir(project_id).exists()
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


def test_cancel_reports_a_stitch_that_does_not_stop_in_time(
    manager: StudioStitchManager,
    store: StudioProjectStore,
    ffmpeg: FakeFFmpeg,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transcoding, drive_answers = threading.Event(), threading.Event()

    def hang(_: threading.Event) -> None:
        transcoding.set()
        drive_answers.wait(10)

    ffmpeg.before_transcode = hang
    monkeypatch.setattr(job_manager_module, "_CANCEL_WAIT_SEC", 0.01)
    project_id = _new_project(store, tmp_path)
    manager.start(project_id)
    assert transcoding.wait(5)

    with pytest.raises(StudioProjectBusyError, match="has not stopped yet"):
        manager.cancel(project_id)

    assert manager.is_running(project_id)
    drive_answers.set()
    assert wait_for_stitch(store, project_id).status == "cancelled"


def test_cancel_after_the_end_of_a_stitch_is_refused(
    manager: StudioStitchManager,
    store: StudioProjectStore,
    ffmpeg: FakeFFmpeg,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cancel_events: list[threading.Event] = []
    ffmpeg.before_transcode = cancel_events.append
    project_id = _new_project(store, tmp_path)
    cancellation = OtherThread(lambda: manager.cancel(project_id))
    publish = StudioProjectStore.publish_review

    def cancel_first(*args: Any) -> None:
        cancellation.start()
        assert cancel_events[0].wait(5)
        publish(*args)

    monkeypatch.setattr(StudioProjectStore, "publish_review", cancel_first)

    manager.start(project_id)

    assert wait_for_stitch(store, project_id).status == "completed"
    cancellation.finish()
    assert isinstance(cancellation.error, StudioProjectBusyError)
    assert "stitch was completed before it could be cancelled" in str(cancellation.error)
    assert _review_text(store, project_id)


def test_stitch_of_another_process_cannot_be_cancelled(
    manager: StudioStitchManager, store: StudioProjectStore, tmp_path: Path
) -> None:
    project_id = _new_project(store, tmp_path)
    store.update(project_id, lambda project: project.with_stitch(status="processing"))

    with pytest.raises(StudioProjectBusyError, match="Another process is stitching"):
        manager.cancel(project_id)

    assert store.get(project_id).stitch_state.status == "processing"
    assert not manager.is_running(project_id)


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
    assert _review_text(store, project_id) == "1-період.MOV;"


def test_stitch_never_writes_through_a_linked_temp_folder(
    manager: StudioStitchManager, store: StudioProjectStore, ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    project_id = _new_project(store, tmp_path)
    footage = source_file(tmp_path / "outside", "seg_0000.mp4")
    link_folder(store.project_dir(project_id) / STITCH_TMP_DIRNAME, footage.parent)

    manager.start(project_id)
    state = wait_for_stitch(store, project_id)

    assert state.status == "failed"
    assert "is a link" in str(state.error_message)
    assert ffmpeg.transcodes == []
    assert footage.read_bytes() == b"source footage"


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
        self.failing_updates = failing_updates
        self._updates = 0

    def update(self, project_id: UUID, change: ProjectChange) -> StudioProject:
        self._updates += 1
        if self._updates in self.failing_updates:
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


@pytest.mark.parametrize(("retry", "status"), [("cancel", "failed"), ("start", "completed")])
def test_end_of_a_stitch_that_was_not_saved_is_saved_later(
    ffmpeg: FakeFFmpeg,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    retry: str,
    status: str,
) -> None:
    store = _FlakyStore(tmp_path / "projects", range(3, 100))
    manager = StudioStitchManager(store, StudioStitcher(ffmpeg))  # type: ignore[arg-type]
    project_id = _new_project(store, tmp_path)
    with caplog.at_level(logging.ERROR):
        manager.start(project_id)
        wait_until_stopped(manager, project_id)
    assert "was not saved" in caplog.text
    assert store.get(project_id).stitch_state.is_active
    with pytest.raises(StudioProjectStorageError, match="The drive is busy"):
        manager.cancel(project_id)

    store.failing_updates = range(0)
    getattr(manager, retry)(project_id)

    assert wait_for_stitch(store, project_id).status == status
    manager.shutdown()


@pytest.fixture
def unsaved_failure(
    ffmpeg: FakeFFmpeg, tmp_path: Path
) -> Iterator[tuple[StudioStitchManager, UUID]]:
    """A manager that could not save the end of a stitch, which it can do now."""
    store = _FlakyStore(tmp_path / "projects", range(3, 100))
    manager = StudioStitchManager(store, StudioStitcher(ffmpeg))  # type: ignore[arg-type]
    project_id = _new_project(store, tmp_path)
    manager.start(project_id)
    wait_until_stopped(manager, project_id)
    store.failing_updates = range(0)
    yield manager, project_id
    manager.shutdown()


@pytest.fixture
def other_process(
    unsaved_failure: tuple[StudioStitchManager, UUID], ffmpeg: FakeFFmpeg, tmp_path: Path
) -> Iterator[tuple[StudioStitchManager, StudioProjectStore]]:
    """Another process, e.g. studio-stitch, that opens the folder afterwards and recovers it."""
    store = StudioProjectStore(tmp_path / "projects")
    manager = StudioStitchManager(store, StudioStitcher(ffmpeg))  # type: ignore[arg-type]
    yield manager, store
    manager.shutdown()


def test_failure_saved_late_does_not_replace_a_newer_result(
    unsaved_failure: tuple[StudioStitchManager, UUID],
    other_process: tuple[StudioStitchManager, StudioProjectStore],
) -> None:
    (manager, project_id), (other_manager, store) = unsaved_failure, other_process
    other_manager.start(project_id)
    assert wait_for_stitch(store, project_id).status == "completed"
    stitched = store.get(project_id)

    manager.cancel(project_id)

    assert store.get(project_id) == stitched


def test_failure_saved_late_does_not_end_a_stitch_of_another_process(
    unsaved_failure: tuple[StudioStitchManager, UUID],
    other_process: tuple[StudioStitchManager, StudioProjectStore],
    ffmpeg: FakeFFmpeg,
) -> None:
    (manager, project_id), (other_manager, store) = unsaved_failure, other_process
    gate = TranscodeGate(ffmpeg)
    other_manager.start(project_id)
    assert gate.reached.wait(5)

    with pytest.raises(StudioProjectBusyError, match="Another process is stitching"):
        manager.cancel(project_id)

    assert store.get(project_id).stitch_state.status == "processing"
    gate.opened.set()
    assert wait_for_stitch(store, project_id).status == "completed"


def test_end_of_a_stitch_that_was_never_saved_is_repaired_by_a_restart(
    ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    store = _FlakyStore(tmp_path / "projects", range(3, 100))
    manager = StudioStitchManager(store, StudioStitcher(ffmpeg))  # type: ignore[arg-type]
    project_id = _new_project(store, tmp_path)

    manager.start(project_id)
    manager.shutdown()

    assert store.get(project_id).stitch_state.is_active
    recovered = StudioProjectStore(tmp_path / "projects").get(project_id)
    assert recovered.stitch_state.error_message == INTERRUPTED_STITCH_MESSAGE


def test_folder_removed_during_a_stitch_does_not_block_the_queue(
    manager: StudioStitchManager, store: StudioProjectStore, ffmpeg: FakeFFmpeg, tmp_path: Path
) -> None:
    removed, waiting = (_new_project(store, tmp_path, name) for name in ("a.MOV", "b.MOV"))
    project_file = store.project_dir(removed) / PROJECT_FILENAME
    ffmpeg.before_transcode = lambda _: project_file.unlink(missing_ok=True)

    manager.start(removed)
    manager.start(waiting)

    assert wait_for_stitch(store, waiting).status == "completed"
    assert not manager.is_running(removed)
    with pytest.raises(StudioProjectNotFoundError):
        manager.cancel(removed)
