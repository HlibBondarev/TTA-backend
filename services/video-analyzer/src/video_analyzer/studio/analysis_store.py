"""Drafts, evidence and crop sheets of analysed projects, kept in the project folders."""

from __future__ import annotations

import logging
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError

from video_analyzer.schemas.draft import CamelCaseModel
from video_analyzer.studio.draft_models import (
    StudioAnalysisDraft,
    StudioAnalysisEvidence,
    StudioDraftVersion,
)
from video_analyzer.studio.errors import (
    StudioCropSheetNotFoundError,
    StudioDraftNotFoundError,
    StudioError,
    StudioProjectBusyError,
    StudioProjectStorageError,
)
from video_analyzer.studio.pass1_cache import Pass1Cache
from video_analyzer.studio.pass1_dual import check_cancelled
from video_analyzer.studio.project_files import (
    ANALYSIS_CROPS_DIRNAME,
    ANALYSIS_TMP_DIRNAME,
    DRAFT_FILENAME,
    crop_sheet_name,
    evidence_name,
    is_own_crops_name,
    temp_name,
)
from video_analyzer.studio.project_models import StudioProject
from video_analyzer.studio.project_store import (
    ProjectChange,
    StudioProjectStore,
    is_source_clip,
    replace_with_retry,
    roster_inputs,
)
from video_analyzer.studio.team_context import require_same_match

logger = logging.getLogger(__name__)


class StudioAnalysisStore:
    """Reads and replaces the analysis files next to ``studio_project.json``.

    A draft needs its evidence and its crop sheets. Their names tell which draft, and which
    revision of it, they belong to, so a new draft never overwrites what the old one needs.
    ``studio_draft.json`` is replaced after everything behind the new draft was written, and the
    files of the old one are deleted at the very end. So the stored draft is always complete,
    whatever fails in between.
    """

    def __init__(self, projects: StudioProjectStore) -> None:
        self._projects = projects

    @property
    def projects(self) -> StudioProjectStore:
        """The store of the analysed projects."""
        return self._projects

    def draft(self, project_id: UUID) -> StudioAnalysisDraft:
        """Return the draft of the last successful analysis.

        Raises:
            StudioDraftNotFoundError: The project has not been analysed yet.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The draft cannot be read.
        """
        with self._projects.locked():
            draft = self._read(project_id, StudioAnalysisDraft, DRAFT_FILENAME)
            if draft is None:
                self._projects.get(project_id)
                raise StudioDraftNotFoundError(f"Studio project '{project_id}' has no draft yet.")
            return draft

    def draft_with_evidence(
        self, project_id: UUID
    ) -> tuple[StudioAnalysisDraft, StudioAnalysisEvidence]:
        """Return the draft and what its attributions are based on, event by event.

        Raises:
            StudioProjectStorageError: The evidence is missing or belongs to another draft.
            StudioError: See :meth:`draft`.
        """
        with self._projects.locked():
            draft = self.draft(project_id)
            evidence = self._read(
                project_id,
                StudioAnalysisEvidence,
                ANALYSIS_CROPS_DIRNAME,
                evidence_name(draft.draft_id, draft.revision),
            )
        if evidence is None or not _belong_together(draft, evidence):
            raise StudioProjectStorageError(
                f"The evidence of the draft of project '{project_id}' is missing; analyze the "
                "project again."
            )
        return draft, evidence

    def crop_sheet(self, project_id: UUID, event_id: UUID, *, is_retry: bool = False) -> Path:
        """Return the image with the cap crops of an event.

        Args:
            project_id: Analysed project.
            event_id: Event of its draft.
            is_retry: Return the sheet of the second player that was tried instead.

        Raises:
            StudioCropSheetNotFoundError: There is no such image.
            StudioProjectStorageError: The file is a link.
        """
        name = crop_sheet_name(event_id, is_retry=is_retry)
        path = self._projects.own_path(project_id, ANALYSIS_CROPS_DIRNAME, name)
        if not path.is_file():
            raise StudioCropSheetNotFoundError(f"Event '{event_id}' has no crop sheet.")
        return path

    def pass1_cache(self, project_id: UUID) -> Pass1Cache:
        """Return the Pass 1 answers that an earlier analysis of the project left behind."""
        return Pass1Cache(self._projects, project_id)

    @contextmanager
    def work_dir(self, project_id: UUID) -> Iterator[Path]:
        """Provide an empty folder for the files of one analysis and delete it afterwards.

        Raises:
            StudioProjectStorageError: The folder is a link, or cannot be created or emptied.
        """
        path = self._projects.own_path(project_id, ANALYSIS_TMP_DIRNAME)
        shutil.rmtree(path, ignore_errors=True)
        try:
            path.mkdir(exist_ok=True)
            leftover = next(path.iterdir(), None)
        except OSError as exc:
            raise StudioProjectStorageError(
                f"The analysis folder of project '{project_id}' cannot be created: {exc.strerror}."
            ) from exc
        if leftover is not None:  # It would stop the analysis later, after the paid requests.
            raise StudioProjectStorageError(
                f"The analysis folder of project '{project_id}' cannot be emptied: "
                f"'{leftover.name}' is still there. Close the program that uses it and try again."
            )
        try:
            yield path
        finally:
            shutil.rmtree(path, ignore_errors=True)

    def publish(
        self,
        draft: StudioAnalysisDraft,
        evidence: StudioAnalysisEvidence,
        crop_sheets: Path,
        change: ProjectChange,
        cancel_event: threading.Event,
    ) -> None:
        """Replace the draft of a project by the result of a new analysis.

        The files and the state of the project change together. If one of them cannot be saved,
        the old draft stays in use with everything that belongs to it.

        Args:
            draft: New draft; it names the project.
            evidence: Evidence of the draft.
            crop_sheets: Folder with the new crop sheets, on the drive of the project; they are
                moved.
            change: Returns the project with the new analysis state.
            cancel_event: Set if the analysis was cancelled, which has no effect any more once
                the first file is replaced.

        Raises:
            FFmpegCancelledError: ``cancel_event`` is set.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The files cannot be written.
        """
        project_id = draft.project_id
        with self._projects.locked():
            check_cancelled(cancel_event)
            self._projects.get(project_id)
            try:
                with self._old_draft_kept_on_failure(project_id):
                    self._move_crop_sheets(project_id, crop_sheets)
                    self._write(draft, evidence)
                    self._projects.update(project_id, change)
            finally:
                self._delete_unused_files(project_id)
            self._projects.drop_pass1_cache(project_id)

    def save_revision(
        self,
        draft: StudioAnalysisDraft,
        evidence: StudioAnalysisEvidence,
        attributed: StudioProject,
    ) -> StudioAnalysisDraft:
        """Replace a draft by its next revision.

        Args:
            draft: Changed copy of the stored draft, still with the stored revision.
            evidence: Evidence of the draft.
            attributed: Project with the players to whom the events were attributed.

        Returns:
            The draft as saved.

        Raises:
            StudioDraftOutdatedError: The teams or events of the match were changed meanwhile.
            StudioProjectBusyError: The stored draft is not the one that was changed any more, or
                the project has other players in the water by now.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The files cannot be read or written; the old revision
                stays in use.
        """
        project_id = draft.project_id
        with self._projects.locked():
            project = self._projects.get(project_id)
            stored = self._read(project_id, StudioDraftVersion, DRAFT_FILENAME)
            changed = StudioDraftVersion(draft_id=draft.draft_id, revision=draft.revision)
            if project.analysis_state.is_active or stored != changed:
                raise StudioProjectBusyError("The draft was changed in the meantime; try again.")
            require_same_match(project, draft)
            if roster_inputs(project) != roster_inputs(attributed):
                raise StudioProjectBusyError(
                    "The players of the project were changed in the meantime; try again."
                )
            saved = draft.model_copy(update={"revision": draft.revision + 1})
            try:
                self._write(saved, evidence)
            finally:
                self._delete_unused_files(project_id)
            return saved

    @contextmanager
    def _old_draft_kept_on_failure(self, project_id: UUID) -> Iterator[None]:
        """Put the stored draft back if it was replaced, but a later step has failed.

        Its copy is made in advance: going back must not need any space on a full drive.
        """
        draft = self._projects.own_path(project_id, DRAFT_FILENAME)
        backup = draft.with_name(temp_name(draft.name))
        try:
            has_backup = _back_up(draft, backup)
            try:
                yield
            except Exception:
                _restore(draft, backup if has_backup else None)
                raise
        finally:
            with suppress(OSError):  # A leftover is deleted together with the project.
                backup.unlink(missing_ok=True)

    def _move_crop_sheets(self, project_id: UUID, crop_sheets: Path) -> None:
        try:
            self._projects.own_path(project_id, ANALYSIS_CROPS_DIRNAME).mkdir(exist_ok=True)
            for sheet in crop_sheets.iterdir():
                destination = self._projects.own_path(
                    project_id, ANALYSIS_CROPS_DIRNAME, sheet.name
                )
                replace_with_retry(sheet, destination)
        except OSError as exc:
            raise StudioProjectStorageError(
                f"The crop sheets of project '{project_id}' cannot be saved: {exc.strerror}."
            ) from exc

    def _write(self, draft: StudioAnalysisDraft, evidence: StudioAnalysisEvidence) -> None:
        """Save a draft after its evidence, so that the stored draft never lacks it."""
        self._projects.write_own_file(
            draft.project_id,
            _to_json(evidence),
            ANALYSIS_CROPS_DIRNAME,
            evidence_name(draft.draft_id, draft.revision),
        )
        self._projects.write_own_file(draft.project_id, _to_json(draft), DRAFT_FILENAME)

    def _read[T: CamelCaseModel](
        self, project_id: UUID, document: type[T], *names: str
    ) -> T | None:
        """Return a stored document, or ``None`` when the file does not exist."""
        path = self._projects.own_path(project_id, *names)
        try:
            return document.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StudioProjectStorageError(
                f"'{path.name}' of project '{project_id}' cannot be read: {exc.strerror}."
            ) from exc
        except ValidationError as exc:
            raise StudioProjectStorageError(
                f"'{path.name}' of project '{project_id}' is damaged or has an unsupported version."
            ) from exc

    def _delete_unused_files(self, project_id: UUID) -> None:
        """Delete the evidence and the crop sheets of every draft but the stored one.

        A source clip is never touched, whatever its name is. What cannot be deleted now is
        deleted after the next change.
        """
        try:
            project = self._projects.get(project_id)
            used = _files_behind(self._read(project_id, StudioAnalysisDraft, DRAFT_FILENAME))
            for entry in self._projects.own_path(project_id, ANALYSIS_CROPS_DIRNAME).iterdir():
                is_unused = is_own_crops_name(entry.name) and entry.name not in used
                if is_unused and not is_source_clip(project, entry):
                    entry.unlink()
        except (OSError, StudioError) as exc:
            logger.warning(
                "Old analysis files of Studio project %s are still there: %s", project_id, exc
            )


def _files_behind(draft: StudioAnalysisDraft | None) -> set[str]:
    """Return the names of the evidence and of all crop sheets that a draft may have."""
    if draft is None:
        return set()
    sheets = {
        crop_sheet_name(event.id, is_retry=is_retry)
        for event in draft.events
        for is_retry in (False, True)
    }
    return sheets | {evidence_name(draft.draft_id, draft.revision)}


def _back_up(draft: Path, backup: Path) -> bool:
    """Copy the stored draft; return ``False`` if there is none."""
    try:
        shutil.copyfile(draft, backup)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise StudioProjectStorageError(
            f"'{draft.name}' cannot be replaced: {exc.strerror}."
        ) from exc
    return True


def _restore(draft: Path, backup: Path | None) -> None:
    """Go back to the old draft, or to none if there was none."""
    try:
        if backup is None:
            draft.unlink(missing_ok=True)
        else:
            replace_with_retry(backup, draft)
    except OSError as exc:
        # Whichever draft is there now, everything behind it is there as well.
        logger.warning("The old draft in %s was not restored: %s", draft.parent, exc)


def _belong_together(draft: StudioAnalysisDraft, evidence: StudioAnalysisEvidence) -> bool:
    return evidence.draft_id == draft.draft_id and [item.event_id for item in evidence.events] == [
        event.id for event in draft.events
    ]


def _to_json(document: CamelCaseModel) -> bytes:
    return document.model_dump_json(by_alias=True, indent=2).encode("utf-8")
