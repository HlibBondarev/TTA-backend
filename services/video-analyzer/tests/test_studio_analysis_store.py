"""Files of a draft: names, links, atomic replacement, recovery and deletion (#279)."""

from __future__ import annotations

import os
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from tests.protocol_support import lineup_id
from tests.studio_analysis_support import presence
from tests.studio_support import link_folder, make_clip, make_segment, make_segment_map
from tests.studio_workspace import FakeStudio
from video_analyzer.media.ffmpeg_client import FFmpegCancelledError
from video_analyzer.studio import analysis_store, project_store
from video_analyzer.studio.analysis_store import StudioAnalysisStore
from video_analyzer.studio.draft_models import StudioAnalysisDraft, StudioAnalysisEvidence
from video_analyzer.studio.errors import (
    StudioCropSheetNotFoundError,
    StudioDraftNotFoundError,
    StudioProjectBusyError,
    StudioProjectNotFoundError,
    StudioProjectStorageError,
)
from video_analyzer.studio.project_files import (
    ANALYSIS_CROPS_DIRNAME,
    ANALYSIS_TMP_DIRNAME,
    DRAFT_FILENAME,
    PROJECT_FILENAME,
    crop_sheet_name,
    evidence_name,
    is_crop_sheet_name,
    is_own_crops_name,
    is_own_name,
    temp_name,
)
from video_analyzer.studio.project_models import (
    StudioPeriodGoalkeepers,
    StudioProject,
    StudioProjectPatchRequest,
)
from video_analyzer.studio.project_store import ProjectChange, StudioProjectStore

EVENT_ID = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
EVIDENCE_PREFIX = "analysis_evidence."
GOALKEEPERS = StudioPeriodGoalkeepers(home_goalkeeper_lineup_id=lineup_id(1, 13))

type Analysis = tuple[StudioAnalysisDraft, StudioAnalysisEvidence, Path]


def _with_new_draft(project: StudioProject) -> StudioProject:
    return project.with_analysis(has_draft=True, is_stale=True)


def _unchanged(project: StudioProject) -> StudioProject:
    return project


class Files:
    """The stored analysis of one project."""

    def __init__(self, studio: FakeStudio, project_id: UUID) -> None:
        self.projects: StudioProjectStore = studio.store
        self.analyses: StudioAnalysisStore = studio.analyses
        self.project_id = project_id
        self.folder = studio.store.project_dir(project_id)
        self.crops = self.folder / ANALYSIS_CROPS_DIRNAME
        self.draft_file = self.folder / DRAFT_FILENAME

    @property
    def project(self) -> StudioProject:
        return self.projects.get(self.project_id)

    @property
    def recovered(self) -> StudioProject:
        """The project after a restart of the service."""
        return StudioProjectStore(self.folder.parent).get(self.project_id)

    @property
    def stored(self) -> tuple[StudioAnalysisDraft, StudioAnalysisEvidence]:
        return self.analyses.draft_with_evidence(self.project_id)

    @property
    def evidence_file(self) -> Path:
        """The evidence of the stored draft."""
        draft = self.analyses.draft(self.project_id)
        return self.crops / evidence_name(draft.draft_id, draft.revision)

    @property
    def content(self) -> dict[str, bytes]:
        """All files of the project except its own document, with their content."""
        return {
            path.relative_to(self.folder).as_posix(): path.read_bytes()
            for path in self.folder.rglob("*")
            if path.is_file() and path.name != PROJECT_FILENAME
        }

    def forget_analysis(self) -> None:
        """Go back to the project as it was before its first analysis."""
        self.draft_file.unlink()
        shutil.rmtree(self.crops)
        self.projects.update(
            self.project_id, lambda project: project.with_analysis(has_draft=False)
        )

    def publish(
        self,
        analysis: Analysis,
        change: ProjectChange = _unchanged,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.analyses.publish(*analysis, change, cancel_event or threading.Event())

    def next_analysis(self, root: Path) -> Analysis:
        """Return the result of another analysis: new event ids, and a crop sheet for each."""
        draft, evidence = self.analyses.draft_with_evidence(self.project_id)
        sheets = root / "sheets"
        sheets.mkdir()
        for event, known in zip(draft.events, evidence.events, strict=True):
            event.id = known.event_id = uuid4()
            (sheets / crop_sheet_name(event.id)).write_bytes(b"new sheet")
        draft.draft_id = evidence.draft_id = uuid4()
        return draft, evidence, sheets


@pytest.fixture
def files(analysed_studio: tuple[FakeStudio, UUID]) -> Files:
    return Files(*analysed_studio)


def _refuse_to_write(monkeypatch: pytest.MonkeyPatch, prefix: str) -> None:
    """Let the drive be full whenever a file whose name starts like this is saved."""
    write = project_store._write_atomically

    def fail(path: Path, data: bytes) -> None:
        if path.name.startswith(prefix):
            raise OSError(28, "No space left on device")
        write(path, data)

    monkeypatch.setattr(project_store, "_write_atomically", fail)


# --------------------------------------------------------------------- names


@pytest.mark.parametrize(
    ("name", "is_sheet", "is_own"),
    [
        (f"{EVENT_ID}.jpg", True, True),
        (f"{EVENT_ID}_retry.jpg", True, True),
        (evidence_name(EVENT_ID, 1), False, True),
        (evidence_name(EVENT_ID, 20), False, True),
        (temp_name(evidence_name(EVENT_ID, 1)), False, True),
        (f"analysis_evidence.{EVENT_ID}.r0.json", False, False),
        (f"analysis_evidence.{EVENT_ID}.r1.json.bak", False, False),
        (f"analysis_evidence.{EVENT_ID}.json", False, False),
        ("analysis_evidence.json", False, False),
        (f"{str(EVENT_ID).upper()}.jpg", False, False),
        (f"{EVENT_ID}.png", False, False),
        (f"{EVENT_ID}_retry_retry.jpg", False, False),
        (f"../{EVENT_ID}.jpg", False, False),
        (f"{EVENT_ID}.jpg\n", False, False),
        ("photo.jpg", False, False),
        (temp_name(DRAFT_FILENAME), False, False),
    ],
)
def test_only_names_of_the_service_are_its_own(name: str, is_sheet: bool, is_own: bool) -> None:
    assert is_crop_sheet_name(name) is is_sheet
    assert is_own_crops_name(name) is is_own


def test_analysis_files_are_named_after_a_real_uuid() -> None:
    evil: Any = "../../secret"

    assert crop_sheet_name(EVENT_ID) == f"{EVENT_ID}.jpg"
    assert crop_sheet_name(EVENT_ID, is_retry=True) == f"{EVENT_ID}_retry.jpg"
    assert evidence_name(EVENT_ID, 2) == f"analysis_evidence.{EVENT_ID}.r2.json"
    with pytest.raises(ValueError, match="badly formed"):
        crop_sheet_name(evil)
    with pytest.raises(ValueError, match="badly formed"):
        evidence_name(evil, 1)


@pytest.mark.parametrize(
    "name",
    [DRAFT_FILENAME, ANALYSIS_CROPS_DIRNAME, ANALYSIS_TMP_DIRNAME, temp_name(DRAFT_FILENAME)],
)
def test_analysis_files_belong_to_the_project_folder(name: str) -> None:
    assert is_own_name(name)


@pytest.mark.parametrize(
    "names", [("..", "x"), ("analysis_crops", "..", "..", "x"), ("C:/x",), ("",)]
)
def test_names_that_lead_elsewhere_are_refused(files: Files, names: tuple[str, ...]) -> None:
    with pytest.raises(StudioProjectStorageError):
        files.projects.own_path(files.project_id, *names)


# --------------------------------------------------------------------- reading


def test_a_missing_draft_is_not_found(files: Files) -> None:
    files.draft_file.unlink()

    with pytest.raises(StudioDraftNotFoundError):
        files.analyses.draft(files.project_id)
    with pytest.raises(StudioDraftNotFoundError):
        files.analyses.draft_with_evidence(files.project_id)
    with pytest.raises(StudioProjectNotFoundError):
        files.analyses.draft(uuid4())


@pytest.mark.parametrize("content", [b"", b"{", b"{}", b"\xff\xfe"])
def test_a_damaged_draft_is_reported(files: Files, content: bytes) -> None:
    files.draft_file.write_bytes(content)

    with pytest.raises(StudioProjectStorageError, match="is damaged"):
        files.analyses.draft(files.project_id)


def test_an_unreadable_draft_is_reported(files: Files, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_: Path) -> bytes:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "read_bytes", refuse)

    with pytest.raises(StudioProjectStorageError, match="cannot be read: Permission denied"):
        files.analyses.draft(files.project_id)


def test_evidence_must_belong_to_the_draft(files: Files) -> None:
    draft, evidence = files.analyses.draft_with_evidence(files.project_id)
    changed = [
        evidence.model_copy(update={"draft_id": uuid4()}),
        evidence.model_copy(update={"events": evidence.events[:-1]}),
        evidence.model_copy(update={"events": evidence.events[::-1]}),
    ]

    for wrong in changed:
        files.evidence_file.write_text(wrong.model_dump_json(by_alias=True), encoding="utf-8")
        with pytest.raises(StudioProjectStorageError, match="analyze the project again"):
            files.analyses.draft_with_evidence(files.project_id)

    assert files.analyses.draft(files.project_id) == draft


def test_crop_sheets_are_found_by_event(files: Files) -> None:
    event = files.analyses.draft(files.project_id).events[0]

    path = files.analyses.crop_sheet(files.project_id, event.id)

    assert path == files.crops / f"{event.id}.jpg"
    with pytest.raises(StudioCropSheetNotFoundError):
        files.analyses.crop_sheet(files.project_id, event.id, is_retry=True)
    with pytest.raises(StudioCropSheetNotFoundError):
        files.analyses.crop_sheet(files.project_id, uuid4())


# --------------------------------------------------------------------- a new analysis


def test_a_new_draft_replaces_the_old_one_with_its_sheets(files: Files, tmp_path: Path) -> None:
    draft, evidence, sheets = files.next_analysis(tmp_path)
    (files.crops / "note of the coach.txt").write_text("keep", encoding="utf-8")

    files.publish((draft, evidence, sheets), _with_new_draft)

    assert files.analyses.draft_with_evidence(files.project_id) == (draft, evidence)
    assert files.project.analysis_state.is_stale
    assert set(files.content) == {
        "match_review_1080p.mp4",
        DRAFT_FILENAME,
        f"{ANALYSIS_CROPS_DIRNAME}/{evidence_name(draft.draft_id, 1)}",
        f"{ANALYSIS_CROPS_DIRNAME}/note of the coach.txt",
        *(f"{ANALYSIS_CROPS_DIRNAME}/{event.id}.jpg" for event in draft.events),
    }
    assert list(sheets.iterdir()) == []


@pytest.mark.parametrize("prefix", [EVIDENCE_PREFIX, DRAFT_FILENAME, PROJECT_FILENAME])
def test_a_failed_write_keeps_the_old_draft(
    files: Files, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    old, project, before = files.stored, files.project, files.content
    new = files.next_analysis(tmp_path)
    _refuse_to_write(monkeypatch, prefix)

    with pytest.raises(StudioProjectStorageError, match="cannot be saved: No space left"):
        files.publish(new, _with_new_draft)

    assert files.stored == old
    assert files.project == project
    # Neither a file of the old draft is missing, nor is one of the new draft left.
    assert files.content == before


@pytest.mark.parametrize("prefix", [EVIDENCE_PREFIX, DRAFT_FILENAME, PROJECT_FILENAME])
def test_a_failed_write_leaves_nothing_of_the_first_draft(
    files: Files, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    first = files.next_analysis(tmp_path)
    files.forget_analysis()
    before = files.content
    _refuse_to_write(monkeypatch, prefix)

    with pytest.raises(StudioProjectStorageError, match="cannot be saved: No space left"):
        files.publish(first, _with_new_draft)

    assert files.content == before
    assert not files.project.analysis_state.has_draft
    with pytest.raises(StudioDraftNotFoundError):
        files.analyses.draft(files.project_id)


def test_a_draft_that_cannot_be_put_back_stays_complete(
    files: Files,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    draft, evidence, sheets = files.next_analysis(tmp_path)
    move = analysis_store.replace_with_retry

    def refuse_draft(source: Path, destination: Path) -> None:
        if destination == files.draft_file:
            raise PermissionError(13, "Permission denied")
        move(source, destination)

    monkeypatch.setattr(analysis_store, "replace_with_retry", refuse_draft)
    _refuse_to_write(monkeypatch, PROJECT_FILENAME)

    with pytest.raises(StudioProjectStorageError, match="cannot be saved: No space left"):
        files.publish((draft, evidence, sheets))

    assert "was not restored: " in caplog.text
    assert files.stored == (draft, evidence)
    for event in draft.events:
        assert files.analyses.crop_sheet(files.project_id, event.id).is_file()


def test_a_draft_that_cannot_be_copied_is_not_replaced(
    files: Files, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new, before = files.next_analysis(tmp_path), files.content

    def refuse(*_: Path) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copyfile", refuse)

    with pytest.raises(StudioProjectStorageError, match="cannot be replaced: No space left"):
        files.publish(new)

    assert files.content == before


def test_sheets_that_cannot_be_moved_keep_the_old_draft(
    files: Files, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new, before = files.next_analysis(tmp_path), files.content
    last = crop_sheet_name(max(event.id for event in new[0].events))
    move = analysis_store.replace_with_retry

    def refuse_last(source: Path, destination: Path) -> None:
        if source.name == last:
            raise PermissionError(13, "Permission denied")
        move(source, destination)

    monkeypatch.setattr(analysis_store, "replace_with_retry", refuse_last)

    with pytest.raises(StudioProjectStorageError, match="crop sheets .* cannot be saved"):
        files.publish(new)

    assert files.content == before


def test_a_cancelled_analysis_is_not_published(files: Files, tmp_path: Path) -> None:
    new, before = files.next_analysis(tmp_path), files.content
    cancel_event = threading.Event()
    cancel_event.set()

    with pytest.raises(FFmpegCancelledError):
        files.publish(new, cancel_event=cancel_event)

    assert files.content == before


def test_old_sheets_in_use_do_not_fail_the_analysis(
    files: Files,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    draft, evidence, sheets = files.next_analysis(tmp_path)
    unlink = Path.unlink

    def refuse_images(path: Path, missing_ok: bool = False) -> None:
        if path.suffix == ".jpg":
            raise PermissionError(13, "Permission denied")
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", refuse_images)
        files.publish((draft, evidence, sheets))

    assert files.stored == (draft, evidence)
    assert "are still there" in caplog.text

    # The next change deletes them.
    files.analyses.save_revision(draft, evidence, files.project)
    names = {path.name for path in files.crops.glob("*.jpg")}
    assert names == {crop_sheet_name(event.id) for event in draft.events}


def test_a_draft_is_not_published_to_a_deleted_project(files: Files, tmp_path: Path) -> None:
    new = files.next_analysis(tmp_path)
    files.projects.delete(files.project_id)

    with pytest.raises(StudioProjectNotFoundError):
        files.publish(new)

    assert not files.folder.exists()


# --------------------------------------------------------------------- revisions


def test_a_revision_replaces_the_draft_and_its_evidence(files: Files) -> None:
    draft, evidence = files.stored
    before = files.content

    saved = files.analyses.save_revision(draft, evidence, files.project)

    assert saved == draft.model_copy(update={"revision": 2})
    assert files.stored == (saved, evidence)
    changed = {name for name, _ in files.content.items() ^ before.items()}
    assert changed == {
        DRAFT_FILENAME,
        f"{ANALYSIS_CROPS_DIRNAME}/{evidence_name(draft.draft_id, 1)}",
        f"{ANALYSIS_CROPS_DIRNAME}/{evidence_name(draft.draft_id, 2)}",
    }


@pytest.mark.parametrize("prefix", [EVIDENCE_PREFIX, DRAFT_FILENAME])
def test_a_failed_write_keeps_the_old_revision(
    files: Files, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    draft, evidence = files.stored
    before = files.content
    _refuse_to_write(monkeypatch, prefix)

    with pytest.raises(StudioProjectStorageError, match="cannot be saved: No space left"):
        files.analyses.save_revision(draft, evidence, files.project)

    assert files.stored == (draft, evidence)
    assert files.content == before


def test_a_revision_of_an_old_draft_is_refused(files: Files) -> None:
    draft, evidence = files.stored
    files.analyses.save_revision(draft, evidence, files.project)
    other = draft.model_copy(update={"draft_id": uuid4(), "revision": 2})

    for outdated in (draft, other):
        with pytest.raises(StudioProjectBusyError, match="draft was changed in the meantime"):
            files.analyses.save_revision(outdated, evidence, files.project)

    assert files.analyses.draft(files.project_id).revision == 2


def test_no_revision_is_saved_during_an_analysis(files: Files) -> None:
    draft, evidence = files.stored
    files.projects.update(
        files.project_id, lambda project: project.with_analysis(status="processing")
    )

    with pytest.raises(StudioProjectBusyError):
        files.analyses.save_revision(draft, evidence, files.project)


@pytest.mark.parametrize(
    ("change", "is_refused"),
    [
        ({"presences": [presence(lineup_id(1, 7), 0.0, 90.0)]}, True),
        ({"goalkeepers_by_period": {"1": GOALKEEPERS}}, True),
        ({"home_captain_lineup_id": lineup_id(1, 7)}, True),
        ({"guest_captain_lineup_id": lineup_id(2, 5)}, True),
        ({"notes": "Good match"}, False),
    ],
)
def test_a_revision_for_players_that_have_changed_is_refused(
    files: Files, change: dict[str, Any], is_refused: bool
) -> None:
    draft, evidence = files.stored
    attributed, before = files.project, files.content
    files.projects.patch(files.project_id, StudioProjectPatchRequest(**change))

    if not is_refused:
        assert files.analyses.save_revision(draft, evidence, attributed).revision == 2
        return
    with pytest.raises(StudioProjectBusyError, match="players .* were changed in the meantime"):
        files.analyses.save_revision(draft, evidence, attributed)
    assert files.content == before


# --------------------------------------------------------------------- footage


@pytest.mark.parametrize("is_current_clip", [True, False])
def test_footage_named_like_a_crop_sheet_is_never_deleted(
    files: Files, tmp_path: Path, is_current_clip: bool
) -> None:
    footage, obsolete = (files.crops / crop_sheet_name(name) for name in (EVENT_ID, uuid4()))
    clip = make_clip(footage)
    # The review video may still be made of a file that is no clip of the project any more.
    segment_map = make_segment_map(make_segment(clip, 0.0, 600.0))
    files.projects.update(
        files.project_id,
        lambda project: (
            project.model_copy(update={"period_clips": [clip]})
            if is_current_clip
            else project.with_stitch(segment_map=segment_map)
        ),
    )
    footage.write_bytes(b"only copy")
    changes: list[Callable[[], object]] = [
        lambda: files.publish(files.next_analysis(tmp_path)),
        lambda: files.analyses.save_revision(*files.stored, files.project),
    ]

    for change in changes:
        obsolete.write_bytes(b"old sheet")
        change()

        assert footage.read_bytes() == b"only copy"
        assert not obsolete.exists()


# --------------------------------------------------------------------- recovery


def test_a_restart_finds_a_draft_that_was_just_saved(files: Files) -> None:
    files.projects.update(
        files.project_id,
        lambda project: project.with_analysis(status="processing", has_draft=False),
    )

    assert files.recovered.analysis_state.has_draft


def test_a_restart_leaves_a_project_alone_that_knows_its_draft(files: Files) -> None:
    before = files.project

    assert files.recovered == before


@pytest.mark.parametrize(
    ("status", "expected"), [("processing", "failed"), ("completed", "completed")]
)
@pytest.mark.parametrize("loss", ["draft", "draft content", "evidence", "evidence revision"])
def test_a_restart_does_not_trust_an_incomplete_draft(
    files: Files, loss: str, status: str, expected: str
) -> None:
    evidence = files.evidence_file
    if loss == "draft":
        files.draft_file.unlink()
    elif loss == "draft content":
        files.draft_file.write_bytes(files.draft_file.read_bytes()[:100])
    elif loss == "evidence":
        evidence.unlink()
    else:
        evidence.rename(evidence.with_name(evidence.name.replace(".r1.", ".r2.")))
    files.projects.update(files.project_id, lambda project: project.with_analysis(status=status))

    state = files.recovered.analysis_state

    assert (state.status, state.has_draft) == (expected, False)


# --------------------------------------------------------------------- temp files


def test_the_work_folder_is_always_empty_and_temporary(files: Files) -> None:
    leftovers = files.folder / ANALYSIS_TMP_DIRNAME
    leftovers.mkdir()
    (leftovers / "old.mp4").write_bytes(b"old")

    def work() -> None:
        with files.analyses.work_dir(files.project_id) as work_dir:
            assert work_dir == leftovers
            assert list(work_dir.iterdir()) == []
            (work_dir / "new.mp4").write_bytes(b"new")
            raise RuntimeError("failed")

    with pytest.raises(RuntimeError, match="failed"):
        work()

    assert not leftovers.exists()


def test_a_work_folder_that_cannot_be_created_is_reported(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: Any, **__: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "mkdir", refuse)
    work_dir = files.analyses.work_dir(files.project_id)

    with pytest.raises(StudioProjectStorageError, match="No space left"):
        work_dir.__enter__()


# --------------------------------------------------------------------- links


@pytest.fixture
def footage(tmp_path: Path) -> Path:
    """A folder outside the project that nothing may change."""
    folder = tmp_path / "footage"
    folder.mkdir()
    (folder / f"{EVENT_ID}.jpg").write_bytes(b"only copy")
    return folder


def _replace_by_link(path: Path, target: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()
    link_folder(path, target)


def test_a_linked_crops_folder_is_never_followed(
    files: Files, footage: Path, tmp_path: Path
) -> None:
    new = files.next_analysis(tmp_path)
    _replace_by_link(files.crops, footage)

    with pytest.raises(StudioProjectStorageError, match="is a link"):
        files.analyses.crop_sheet(files.project_id, EVENT_ID)
    with pytest.raises(StudioProjectStorageError, match="is a link"):
        files.analyses.draft_with_evidence(files.project_id)
    with pytest.raises(StudioProjectStorageError, match="is a link"):
        files.publish(new)

    assert [entry.name for entry in footage.iterdir()] == [f"{EVENT_ID}.jpg"]


def test_a_linked_draft_is_never_followed(files: Files, footage: Path) -> None:
    draft, evidence = files.stored
    _replace_by_link(files.draft_file, footage)

    with pytest.raises(StudioProjectStorageError, match="is a link"):
        files.analyses.draft(files.project_id)
    with pytest.raises(StudioProjectStorageError, match="is a link"):
        files.analyses.save_revision(draft, evidence, files.project)


def test_a_linked_work_folder_is_never_emptied(files: Files, footage: Path) -> None:
    _replace_by_link(files.folder / ANALYSIS_TMP_DIRNAME, footage)
    files.projects.update(
        files.project_id, lambda project: project.with_analysis(status="processing")
    )
    work_dir = files.analyses.work_dir(files.project_id)

    recovered = files.projects.recover_interrupted_analysis(files.project_id)

    assert recovered.analysis_state.status == "failed"
    with pytest.raises(StudioProjectStorageError, match="is a link"):
        work_dir.__enter__()
    assert (footage / f"{EVENT_ID}.jpg").read_bytes() == b"only copy"


# --------------------------------------------------------------------- deletion


def test_an_analysed_project_is_deleted_with_all_its_files(files: Files) -> None:
    (files.folder / temp_name(DRAFT_FILENAME)).write_bytes(b"left by a crash")
    (files.crops / evidence_name(EVENT_ID, 3)).write_bytes(b"left by a crash")
    (files.crops / temp_name(evidence_name(EVENT_ID, 4))).write_bytes(b"left by a crash")
    (files.crops / f"{EVENT_ID}_retry.jpg").write_bytes(b"sheet")

    files.projects.delete(files.project_id)

    assert not files.folder.exists()
    assert os.listdir(files.folder.parent) == []


def test_foreign_files_next_to_the_crops_prevent_the_deletion(files: Files) -> None:
    foreign = files.crops / "best goal.jpg"
    foreign.write_bytes(b"only copy")

    with pytest.raises(StudioProjectBusyError, match="other files: analysis_crops/best goal.jpg"):
        files.projects.delete(files.project_id)

    assert foreign.read_bytes() == b"only copy"
    assert files.analyses.draft(files.project_id).events


def test_deleting_a_project_does_not_follow_links(files: Files, footage: Path) -> None:
    _replace_by_link(files.crops, footage)
    _replace_by_link(files.folder / ANALYSIS_TMP_DIRNAME, footage)

    files.projects.delete(files.project_id)

    assert not files.folder.exists()
    assert (footage / f"{EVENT_ID}.jpg").read_bytes() == b"only copy"
