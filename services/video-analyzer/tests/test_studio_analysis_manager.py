"""Background analyses: queueing, exclusion, cancellation, failures and recovery (#279)."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from tests.protocol_support import lineup_id, studio_payload
from tests.studio_analysis_support import (
    GEMINI_KEY,
    FakeCapResolver,
    period_map,
    presence,
    protocol_of,
    seen,
)
from tests.studio_support import (
    FakeFFmpeg,
    OtherThread,
    TranscodeGate,
    make_clip,
    source_file,
    wait_for_stitch,
)
from tests.studio_workspace import FakeStudio, VisionGate, wait_for_job
from video_analyzer.studio import job_manager as job_manager_module
from video_analyzer.studio import project_store
from video_analyzer.studio.analyzer import StudioAnalysisJob, StudioAnalyzer, StudioFindings
from video_analyzer.studio.draft_models import StudioAnalyzeRequest, StudioReattributeRequest
from video_analyzer.studio.errors import (
    StudioAnalysisUnavailableError,
    StudioDraftNotFoundError,
    StudioProjectBusyError,
    StudioProjectNotFoundError,
    StudioProjectStorageError,
    StudioReviewNotReadyError,
)
from video_analyzer.studio.project_files import (
    ANALYSIS_CROPS_DIRNAME,
    ANALYSIS_TMP_DIRNAME,
    DRAFT_FILENAME,
    PASS1_CACHE_DIRNAME,
    PROJECT_FILENAME,
    evidence_name,
)
from video_analyzer.studio.project_models import StudioProject, StudioProjectPatchRequest
from video_analyzer.studio.project_store import (
    INTERRUPTED_ANALYSIS_MESSAGE,
    ProjectChange,
    StudioProjectStore,
)
from video_analyzer.studio.stitch_manager import StudioStitchManager
from video_analyzer.studio.stitcher import StudioStitcher

_WAIT_SEC = 10.0
ANALYZE = StudioAnalyzeRequest()
BENCH_SEVEN = [presence(lineup_id(1, number), 0.0, 600.0) for number in range(1, 7)]


@pytest.fixture
def studio(tmp_path: Path) -> Iterator[FakeStudio]:
    studio = FakeStudio(tmp_path / "projects")
    yield studio
    studio.manager.shutdown()


@pytest.fixture
def gate(studio: FakeStudio) -> Iterator[VisionGate]:
    gate = VisionGate(studio)
    yield gate
    gate.opened.set()


def _files(studio: FakeStudio, project_id: UUID) -> set[str]:
    folder = studio.store.project_dir(project_id)
    return {str(path.relative_to(folder).as_posix()) for path in folder.rglob("*")}


# --------------------------------------------------------------------- a normal run


def test_an_analysis_is_queued_and_completed_in_the_background(studio: FakeStudio) -> None:
    project_id = studio.add_project()

    queued = studio.manager.start(project_id, ANALYZE).analysis_state
    state = studio.wait(project_id).analysis_state

    assert (queued.status, queued.stage, queued.progress_percent) == ("queued", "queued", 0)
    assert (state.status, state.stage, state.progress_percent) == ("completed", "completed", 100)
    assert (state.has_draft, state.is_stale, state.error_message) == (True, False, None)
    assert state.started_at is not None
    assert state.completed_at is not None
    assert state.started_at <= state.completed_at
    (summary,) = studio.store.list_summaries()
    assert (summary.analysis_status, summary.analysis_progress_percent) == ("completed", 100)
    assert summary.has_draft


def test_the_result_is_stored_in_the_project_folder(studio: FakeStudio) -> None:
    project_id = studio.add_project()

    draft = studio.analyze(project_id)

    sheets = {f"{ANALYSIS_CROPS_DIRNAME}/{event.id}.jpg" for event in draft.events}
    assert len(sheets) == 2
    assert _files(studio, project_id) == {
        "studio_project.json",
        "match_review_1080p.mp4",
        DRAFT_FILENAME,
        ANALYSIS_CROPS_DIRNAME,
        f"{ANALYSIS_CROPS_DIRNAME}/{evidence_name(draft.draft_id, 1)}",
        *sheets,
    }
    assert (draft.revision, draft.project_id) == (1, project_id)


def test_a_new_analysis_replaces_the_old_one(studio: FakeStudio) -> None:
    project_id = studio.add_project()
    old = studio.analyze(project_id)

    new = studio.analyze(project_id)

    assert new.draft_id != old.draft_id
    names = {name.rpartition("/")[2] for name in _files(studio, project_id) if ".jpg" in name}
    assert names == {f"{event.id}.jpg" for event in new.events}


def test_every_step_of_the_progress_is_saved_once(
    studio: FakeStudio, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = studio.add_project()
    saved: list[tuple[str | None, int]] = []
    update = StudioProjectStore.update

    def spy(store: StudioProjectStore, target: UUID, change: ProjectChange) -> StudioProject:
        project = update(store, target, change)
        saved.append((project.analysis_state.stage, project.analysis_state.progress_percent))
        return project

    monkeypatch.setattr(StudioProjectStore, "update", spy)

    studio.analyze(project_id)

    # The job is queued first, and then marked as processing.
    assert saved[:2] == [("queued", 0), ("queued", 0)]
    assert len(set(saved[1:])) == len(saved[1:])
    assert [percent for _, percent in saved] == sorted(percent for _, percent in saved)


def test_unchanged_progress_is_not_saved_again(
    studio: FakeStudio, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = studio.add_project()
    analyze = StudioAnalyzer.analyze
    saved: list[ProjectChange] = []

    def repeat_progress(analyzer: StudioAnalyzer, job: StudioAnalysisJob) -> StudioFindings:
        update = studio.store.update
        with monkeypatch.context() as patch:
            patch.setattr(studio.store, "update", lambda _, change: saved.append(change))
            for _ in range(3):
                job.on_progress("pass1_vlm", 11)
            patch.setattr(studio.store, "update", update)
        return analyze(analyzer, job)

    monkeypatch.setattr(StudioAnalyzer, "analyze", repeat_progress)

    studio.analyze(project_id)

    assert len(saved) == 1


# --------------------------------------------------------------------- one thing at a time


def test_a_project_is_locked_while_it_is_analysed(studio: FakeStudio, gate: VisionGate) -> None:
    project_id = studio.add_project()
    stitches = StudioStitchManager(studio.store, StudioStitcher(FakeFFmpeg()))  # type: ignore[arg-type]
    studio.manager.start(project_id, ANALYZE)
    gate.wait_until_reached()

    with pytest.raises(StudioProjectBusyError, match="already being analysed"):
        studio.manager.start(project_id, ANALYZE)
    with pytest.raises(StudioProjectBusyError, match="being analysed"):
        stitches.start(project_id)
    with pytest.raises(StudioProjectBusyError, match="being analysed"):
        studio.manager.reattribute(project_id, StudioReattributeRequest())
    with pytest.raises(StudioProjectBusyError, match="being analysed"):
        studio.store.delete(project_id)
    stitches.shutdown()
    studio.store.patch(project_id, StudioProjectPatchRequest(notes="written meanwhile"))
    gate.opened.set()

    project = studio.wait(project_id)
    assert project.analysis_state.status == "completed"
    assert project.notes == "written meanwhile"


def test_a_project_is_not_analysed_during_a_stitch(studio: FakeStudio, tmp_path: Path) -> None:
    clip = make_clip(source_file(tmp_path / "clips", "a.mov"))
    project_id = studio.add_project(clips=[clip])
    ffmpeg = FakeFFmpeg()
    transcodes = TranscodeGate(ffmpeg)
    stitches = StudioStitchManager(studio.store, StudioStitcher(ffmpeg))  # type: ignore[arg-type]
    stitches.start(project_id)
    assert transcodes.reached.wait(_WAIT_SEC)

    with pytest.raises(StudioProjectBusyError, match="being stitched"):
        studio.manager.start(project_id, ANALYZE)

    transcodes.opened.set()
    wait_for_stitch(studio.store, project_id)
    stitches.shutdown()
    assert studio.store.get(project_id).analysis_state.status == "not_started"


def test_a_project_is_not_analysed_during_a_reattribution(tmp_path: Path) -> None:
    class SlowResolver(FakeCapResolver):
        """Waits during the rescan of the crop sheets."""

        def __init__(self) -> None:
            super().__init__()
            self.reached, self.opened = threading.Event(), threading.Event()
            self.opened.set()

        def resolve(self, *args: Any, **options: Any) -> Any:
            self.reached.set()
            assert self.opened.wait(_WAIT_SEC)
            return super().resolve(*args, **options)

    resolver = SlowResolver()
    studio = FakeStudio(tmp_path / "projects", resolver=resolver)
    project_id = studio.add_project()
    draft = studio.analyze(project_id)
    resolver.reached.clear()
    resolver.opened.clear()
    results: list[int] = []

    def rescan() -> None:
        request = StudioReattributeRequest(rescan_unresolved_crops=True)
        results.append(studio.manager.reattribute(project_id, request).revision)

    threads = [threading.Thread(target=rescan) for _ in range(2)]
    for thread in threads:
        thread.start()
    assert resolver.reached.wait(_WAIT_SEC)

    with pytest.raises(StudioProjectBusyError, match="being re-attributed"):
        studio.manager.start(project_id, ANALYZE)

    resolver.opened.set()
    for thread in threads:
        thread.join(_WAIT_SEC)
    # The second re-attribution has waited for the first one.
    assert sorted(results) == [draft.revision + 1, draft.revision + 2]
    assert studio.analyze(project_id).revision == 1
    studio.manager.shutdown()


# --------------------------------------------------------------------- what is needed


def test_an_analysis_needs_a_review_video(studio: FakeStudio) -> None:
    unstitched = studio.add_project()
    studio.store.update(unstitched, lambda project: project.with_stitch(segment_map=None))
    lost = studio.add_project()
    (studio.store.project_dir(lost) / "match_review_1080p.mp4").unlink()
    unknown = uuid4()

    with pytest.raises(StudioReviewNotReadyError):
        studio.manager.start(unstitched, ANALYZE)
    with pytest.raises(StudioReviewNotReadyError):
        studio.manager.start(lost, ANALYZE)
    with pytest.raises(StudioProjectNotFoundError):
        studio.manager.start(unknown, ANALYZE)

    assert studio.store.get(lost).analysis_state.status == "not_started"


def test_a_review_video_that_disappears_in_the_queue_is_reported(
    studio: FakeStudio, gate: VisionGate
) -> None:
    running, waiting = studio.add_project(), studio.add_project()
    studio.manager.start(running, ANALYZE)
    gate.wait_until_reached()
    studio.manager.start(waiting, ANALYZE)
    (studio.store.project_dir(waiting) / "match_review_1080p.mp4").unlink()
    gate.opened.set()

    state = studio.wait(waiting).analysis_state

    assert state.status == "failed"
    assert "no review video" in str(state.error_message)


def test_an_analysis_never_deletes_the_footage(studio: FakeStudio) -> None:
    project_id = studio.add_project()
    folder = studio.store.project_dir(project_id) / ANALYSIS_TMP_DIRNAME
    footage = source_file(folder, "p1-0.mov")
    # The review video was made of this file, although the clips have changed since then.
    timeline = period_map((1, 600.0), folder=folder)
    studio.store.update(project_id, lambda project: project.with_stitch(segment_map=timeline))

    with pytest.raises(StudioProjectBusyError, match="temp folder of the service: .*p1-0.mov"):
        studio.manager.start(project_id, ANALYZE)

    assert footage.is_file()
    assert studio.store.get(project_id).analysis_state.status == "not_started"


def test_an_analysis_needs_the_api_key(studio: FakeStudio) -> None:
    project_id = studio.add_project()
    studio.vision.missing = "GEMINI_API_KEY is not configured."

    with pytest.raises(StudioAnalysisUnavailableError, match="GEMINI_API_KEY"):
        studio.manager.start(project_id, ANALYZE)

    assert studio.store.get(project_id).analysis_state.status == "not_started"


# --------------------------------------------------------------------- cancellation


def test_a_running_analysis_can_be_cancelled(studio: FakeStudio, gate: VisionGate) -> None:
    project_id = studio.add_project()
    studio.manager.start(project_id, ANALYZE)
    gate.wait_until_reached()
    gate.open_when_cancelled()

    studio.manager.cancel(project_id)

    state = studio.store.get(project_id).analysis_state
    assert (state.status, state.stage, state.has_draft) == ("cancelled", "cancelled", False)
    assert ANALYSIS_TMP_DIRNAME not in _files(studio, project_id)
    with pytest.raises(StudioDraftNotFoundError):
        studio.analyses.draft(project_id)
    assert studio.analyze(project_id).events


def test_a_queued_analysis_can_be_cancelled(studio: FakeStudio, gate: VisionGate) -> None:
    running, waiting = studio.add_project(), studio.add_project()
    studio.manager.start(running, ANALYZE)
    gate.wait_until_reached()
    studio.manager.start(waiting, ANALYZE)

    studio.manager.cancel(waiting)

    assert studio.store.get(waiting).analysis_state.status == "cancelled"
    gate.opened.set()
    assert studio.wait(running).analysis_state.status == "completed"


def test_a_cancelled_analysis_keeps_the_old_draft(studio: FakeStudio) -> None:
    project_id = studio.add_project()
    old = studio.analyze(project_id)
    gate = VisionGate(studio)
    studio.manager.start(project_id, ANALYZE)
    gate.wait_until_reached()
    gate.open_when_cancelled()

    studio.manager.cancel(project_id)

    assert studio.store.get(project_id).analysis_state.has_draft
    assert studio.analyses.draft(project_id) == old
    assert studio.analyses.crop_sheet(project_id, old.events[0].id).is_file()


def test_a_cancellation_just_before_the_end_keeps_the_old_draft(
    studio: FakeStudio, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = studio.add_project()
    studio.analyze(project_id)
    old, before = studio.analyses.draft_with_evidence(project_id), _files(studio, project_id)
    cancellation = OtherThread(lambda: studio.manager.cancel(project_id))
    attribute = StudioAnalyzer.attribute

    def cancel_afterwards(
        analyzer: StudioAnalyzer, job: StudioAnalysisJob, *findings: Any
    ) -> object:
        result = attribute(analyzer, job, *findings)
        cancellation.start()
        assert job.cancel_event.wait(_WAIT_SEC)
        return result

    monkeypatch.setattr(StudioAnalyzer, "attribute", cancel_afterwards)

    studio.manager.start(project_id, ANALYZE)
    state = studio.wait(project_id).analysis_state

    cancellation.finish()
    assert cancellation.error is None
    assert (state.status, state.has_draft) == ("cancelled", True)
    assert studio.analyses.draft_with_evidence(project_id) == old
    # Only the paid answers of Pass 1 stay for the next analysis.
    left_behind = _files(studio, project_id) - before
    assert left_behind
    assert all(name.startswith(PASS1_CACHE_DIRNAME) for name in left_behind)
    assert before <= _files(studio, project_id)


def test_a_cancellation_after_the_end_is_refused(
    studio: FakeStudio, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = studio.add_project()
    cancellation = OtherThread(lambda: studio.manager.cancel(project_id))
    write = StudioProjectStore.write_own_file

    def cancel_first(store: StudioProjectStore, target: UUID, data: bytes, *names: str) -> None:
        if names == (DRAFT_FILENAME,):
            cancellation.start()
            assert studio.ffmpeg.cancel_event.wait(_WAIT_SEC)
        write(store, target, data, *names)

    monkeypatch.setattr(StudioProjectStore, "write_own_file", cancel_first)

    draft = studio.analyze(project_id)

    cancellation.finish()
    assert isinstance(cancellation.error, StudioProjectBusyError)
    assert "analysis was completed before it could be cancelled" in str(cancellation.error)
    assert studio.analyses.draft_with_evidence(project_id)[0] == draft


@pytest.mark.parametrize(
    ("is_shut_down", "status", "message"),
    [(False, "cancelled", None), (True, "failed", INTERRUPTED_ANALYSIS_MESSAGE)],
)
def test_a_request_that_fails_after_the_cancellation_is_no_failure(
    studio: FakeStudio, gate: VisionGate, is_shut_down: bool, status: str, message: str | None
) -> None:
    project_id = studio.add_project()
    studio.vision.error = RuntimeError("the connection was closed")
    studio.manager.start(project_id, ANALYZE)
    gate.wait_until_reached()
    gate.open_when_cancelled()

    if is_shut_down:
        studio.manager.shutdown()
    else:
        studio.manager.cancel(project_id)

    state = studio.store.get(project_id).analysis_state
    assert (state.status, state.stage, state.error_message) == (status, status, message)


def test_cancelling_an_idle_project_changes_nothing(studio: FakeStudio) -> None:
    project_id = studio.add_project()

    studio.manager.cancel(project_id)

    assert studio.store.get(project_id).analysis_state.status == "not_started"


def test_a_slow_answer_delays_the_end_of_a_cancelled_analysis(
    studio: FakeStudio, gate: VisionGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(job_manager_module, "_CANCEL_WAIT_SEC", 0.01)
    project_id = studio.add_project()
    studio.manager.start(project_id, ANALYZE)
    gate.wait_until_reached()

    with pytest.raises(StudioProjectBusyError, match="analysis has not stopped yet"):
        studio.manager.cancel(project_id)

    gate.opened.set()
    assert studio.wait(project_id).analysis_state.status == "cancelled"


def test_the_analysis_of_another_process_cannot_be_cancelled(studio: FakeStudio) -> None:
    project_id = studio.add_project()
    studio.store.update(project_id, lambda project: project.with_analysis(status="processing"))

    with pytest.raises(StudioProjectBusyError, match="Another process is analysing"):
        studio.manager.cancel(project_id)


# --------------------------------------------------------------------- failures


def test_a_failure_is_reported_without_the_api_key(
    studio: FakeStudio, caplog: pytest.LogCaptureFixture
) -> None:
    project_id = studio.add_project()
    studio.vision.error = RuntimeError(f"no access with key={GEMINI_KEY}")

    with caplog.at_level(logging.ERROR):
        studio.manager.start(project_id, ANALYZE)
        state = studio.wait(project_id).analysis_state

    assert (state.status, state.stage, state.has_draft) == ("failed", "failed", False)
    assert "no access with key=[REDACTED]" in str(state.error_message)
    assert "no access with key=[REDACTED]" in caplog.text
    assert GEMINI_KEY not in caplog.text
    assert ANALYSIS_TMP_DIRNAME not in _files(studio, project_id)


def test_an_unexpected_error_is_reported_with_its_class(
    studio: FakeStudio, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: Any) -> None:
        raise KeyError("scale")

    monkeypatch.setattr(studio.ffmpeg, "probe", fail)
    project_id = studio.add_project()

    studio.manager.start(project_id, ANALYZE)

    state = studio.wait(project_id).analysis_state
    assert (state.status, state.error_message) == ("failed", "KeyError: 'scale'")


def test_a_draft_that_cannot_be_saved_leaves_the_old_one(
    studio: FakeStudio, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = studio.add_project()
    old = studio.analyze(project_id)

    def fail(store: StudioProjectStore, target: UUID, data: bytes, *names: str) -> None:
        raise StudioProjectStorageError("The drive is full.")

    with monkeypatch.context() as patch:
        patch.setattr(StudioProjectStore, "write_own_file", fail)
        studio.manager.start(project_id, ANALYZE)
        state = studio.wait(project_id).analysis_state

    assert (state.status, state.error_message) == ("failed", "The drive is full.")
    draft, evidence = studio.analyses.draft_with_evidence(project_id)
    assert draft == old
    assert evidence.draft_id == old.draft_id


def test_an_analysis_does_not_start_in_a_folder_that_cannot_be_emptied(
    studio: FakeStudio, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = studio.add_project()
    folder = studio.store.project_dir(project_id) / ANALYSIS_TMP_DIRNAME
    source_file(folder / "crops", "old.jpg")
    unlink = os.unlink

    def refuse_old(path: Any, **options: Any) -> None:
        if Path(path).name == "old.jpg":
            raise PermissionError(13, "Permission denied")
        unlink(path, **options)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", refuse_old)
        studio.manager.start(project_id, ANALYZE)
        state = studio.wait(project_id).analysis_state

    assert state.status == "failed"
    assert "cannot be emptied: 'crops' is still there" in str(state.error_message)
    # The paid requests come after this check.
    assert studio.vision.prompts == {}
    assert studio.analyze(project_id).events


@pytest.mark.parametrize("is_readable", [True, False])
def test_a_first_draft_that_cannot_be_removed_again_is_found(
    studio: FakeStudio, monkeypatch: pytest.MonkeyPatch, is_readable: bool
) -> None:
    """The project cannot be saved, and another program holds the new draft at that moment."""
    project_id = studio.add_project()
    folder = studio.store.project_dir(project_id)
    draft_file = folder / DRAFT_FILENAME
    save, unlink, read = project_store._write_atomically, Path.unlink, Path.read_bytes
    refused = []

    def refuse_once(path: Path, data: bytes) -> None:
        if path.name == PROJECT_FILENAME and draft_file.exists() and not refused:
            refused.append(path)
            raise OSError(28, "No space left on device")
        save(path, data)

    def unlink_others(path: Path, missing_ok: bool = False) -> None:
        if path == draft_file:
            raise PermissionError(13, "Permission denied")
        unlink(path, missing_ok=missing_ok)

    def read_others(path: Path) -> bytes:
        if path == draft_file and not is_readable:
            raise PermissionError(13, "Permission denied")
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(project_store, "_write_atomically", refuse_once)
        patch.setattr(Path, "unlink", unlink_others)
        patch.setattr(Path, "read_bytes", read_others)
        studio.manager.start(project_id, ANALYZE)
        failed = studio.wait(project_id).analysis_state

    assert (failed.status, failed.has_draft) == ("failed", is_readable)
    assert "No space left on device" in str(failed.error_message)

    recovered = StudioProjectStore(folder.parent).get(project_id).analysis_state

    assert recovered == failed.model_copy(update={"has_draft": True})
    draft, evidence = studio.analyses.draft_with_evidence(project_id)
    assert evidence.draft_id == draft.draft_id
    assert draft.events


# --------------------------------------------------------------------- restarts


def test_a_shutdown_interrupts_all_analyses(studio: FakeStudio, gate: VisionGate) -> None:
    running, waiting = studio.add_project(), studio.add_project()
    studio.manager.start(running, ANALYZE)
    gate.wait_until_reached()
    studio.manager.start(waiting, ANALYZE)
    gate.open_when_cancelled()

    studio.manager.shutdown()

    for project_id in (running, waiting):
        state = studio.store.get(project_id).analysis_state
        assert (state.status, state.error_message) == ("failed", INTERRUPTED_ANALYSIS_MESSAGE)
    with pytest.raises(StudioProjectBusyError, match="shutting down"):
        studio.manager.start(running, ANALYZE)


@pytest.mark.parametrize("status", ["queued", "processing"])
@pytest.mark.parametrize("has_draft", [False, True])
def test_a_restart_recovers_an_interrupted_analysis(
    studio: FakeStudio, status: str, has_draft: bool
) -> None:
    project_id = studio.add_project()
    if has_draft:
        studio.analyze(project_id)
    studio.store.update(
        project_id, lambda project: project.with_analysis(status=status, has_draft=False)
    )
    leftovers = studio.store.project_dir(project_id) / ANALYSIS_TMP_DIRNAME
    leftovers.mkdir()
    (leftovers / "mezzanine.mp4").write_bytes(b"video")

    restarted = StudioProjectStore(studio.store.project_dir(project_id).parent)

    state = restarted.get(project_id).analysis_state
    assert (state.status, state.error_message) == ("failed", INTERRUPTED_ANALYSIS_MESSAGE)
    # The process may have stopped between saving the draft and saving the project.
    assert state.has_draft is has_draft
    assert not leftovers.exists()


# --------------------------------------------------------------------- outdated drafts


ROWS = [(1, "7:10", "white", 2, "Г")]
SHORT_LINEUP = studio_payload()["guestLineup"][:-1]


@pytest.mark.parametrize(
    ("patch", "is_stale"),
    [
        (lambda: {"protocol": protocol_of(ROWS)}, True),
        (lambda: {"studio_snapshot": studio_payload(guestLineup=SHORT_LINEUP)}, True),
        (lambda: {"single_team_side": "home", "mode": "single_team"}, True),
        (lambda: {"presences": [presence(lineup_id(1, 7), 0.0, 90.0)]}, False),
        (lambda: {"home_captain_lineup_id": lineup_id(1, 7)}, False),
        (lambda: {"notes": "Good match"}, False),
    ],
)
def test_new_match_data_make_a_draft_stale(
    analysed_studio: tuple[FakeStudio, UUID], patch: Callable[[], dict[str, Any]], is_stale: bool
) -> None:
    studio, project_id = analysed_studio

    studio.store.patch(project_id, StudioProjectPatchRequest(**patch()))

    assert studio.store.get(project_id).analysis_state.is_stale is is_stale


def test_a_new_stitch_makes_a_draft_stale_until_the_next_analysis(
    studio: FakeStudio, tmp_path: Path
) -> None:
    project_id = studio.add_project(clips=[make_clip(source_file(tmp_path / "clips", "a.mov"))])
    studio.analyze(project_id)
    stitches = StudioStitchManager(studio.store, StudioStitcher(FakeFFmpeg()))  # type: ignore[arg-type]

    stitches.start(project_id)
    project = wait_for_job(studio.store, stitches, project_id)
    stitches.shutdown()

    assert project.stitch_state.status == "completed"
    assert project.analysis_state.is_stale
    studio.show_review(project)
    studio.analyze(project_id)
    assert not studio.store.get(project_id).analysis_state.is_stale


def test_a_project_without_a_draft_is_never_stale(studio: FakeStudio, tmp_path: Path) -> None:
    project_id = studio.add_project()

    studio.store.patch(project_id, StudioProjectPatchRequest(protocol=protocol_of(ROWS)))

    assert not studio.store.get(project_id).analysis_state.is_stale


def test_a_protocol_attached_during_the_analysis_makes_its_draft_stale(
    studio: FakeStudio, gate: VisionGate
) -> None:
    project_id = studio.add_project()
    studio.manager.start(project_id, ANALYZE)
    gate.wait_until_reached()

    studio.store.patch(project_id, StudioProjectPatchRequest(protocol=protocol_of(ROWS)))
    assert not studio.store.get(project_id).analysis_state.is_stale
    gate.opened.set()

    state = studio.wait(project_id).analysis_state
    assert (state.status, state.is_stale) == ("completed", True)


def test_presences_entered_during_the_analysis_are_used(
    studio: FakeStudio, gate: VisionGate
) -> None:
    project_id = studio.add_project()
    studio.manager.start(project_id, ANALYZE)
    gate.wait_until_reached()

    studio.store.patch(project_id, StudioProjectPatchRequest(presences=BENCH_SEVEN))
    gate.opened.set()

    studio.wait(project_id)
    steal = next(e for e in studio.analyses.draft(project_id).events if e.team_side == "home")
    assert steal.match_lineup_id is None
    assert {item.match_lineup_id for item in steal.candidate_lineup_ids} <= {
        lineup_id(1, number) for number in range(1, 7)
    }


def test_presences_do_not_change_while_the_events_are_attributed(
    studio: FakeStudio, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = studio.add_project()
    patch = StudioProjectPatchRequest(presences=BENCH_SEVEN)
    change = OtherThread(lambda: studio.store.patch(project_id, patch))
    attribute = StudioAnalyzer.attribute

    def change_meanwhile(analyzer: StudioAnalyzer, *args: Any) -> object:
        change.start()
        assert change.is_waiting()
        return attribute(analyzer, *args)

    monkeypatch.setattr(StudioAnalyzer, "attribute", change_meanwhile)

    draft = studio.analyze(project_id)

    change.finish()
    assert change.error is None
    project = studio.store.get(project_id)
    assert (project.analysis_state.status, project.presences) == ("completed", BENCH_SEVEN)
    # The draft was attributed with the players it was saved with; now they can be used.
    steal = next(event for event in draft.events if event.team_side == "home")
    assert steal.match_lineup_id == lineup_id(1, 7)
    updated = studio.manager.reattribute(project_id, StudioReattributeRequest())
    assert next(e for e in updated.events if e.id == steal.id).match_lineup_id is None


def test_the_request_reaches_the_analysis(studio: FakeStudio) -> None:
    studio.vision.events = [seen(100.0, "STEAL")]
    project_id = studio.add_project()

    draft = studio.analyze(project_id, skip_pass2=True, home_cap_color_hint="blue")

    assert draft.cap_colors.home_cap_color == "blue"
    assert [event.team_side for event in draft.events] == ["guest"]
    assert studio.resolver.calls == []
