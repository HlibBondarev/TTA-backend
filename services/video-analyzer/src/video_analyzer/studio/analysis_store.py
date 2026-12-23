"""Drafts, evidence and crop sheets of analysed projects, kept in the project folders."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError

from video_analyzer.schemas.draft import CamelCaseModel
from video_analyzer.studio.draft_models import StudioAnalysisDraft, StudioAnalysisEvidence
from video_analyzer.studio.errors import (
    StudioCropSheetNotFoundError,
    StudioDraftNotFoundError,
    StudioError,
    StudioProjectBusyError,
    StudioProjectStorageError,
)
from video_analyzer.studio.project_files import (
    ANALYSIS_CROPS_DIRNAME,
    ANALYSIS_TMP_DIRNAME,
    DRAFT_FILENAME,
    EVIDENCE_FILENAME,
    crop_sheet_name,
    is_crop_sheet_name,
)
from video_analyzer.studio.project_store import (
    ProjectChange,
    StudioProjectStore,
    replace_with_retry,
)

logger = logging.getLogger(__name__)


class _DraftVersion(CamelCaseModel):
    """Tells which draft a file holds, without a look at its events."""

    draft_id: UUID
    revision: int


class StudioAnalysisStore:
    """Reads and replaces the analysis files next to ``studio_project.json``.

    ``studio_draft.json`` is written last. Its events have new ids after every analysis, so the
    crop sheets of the previous draft stay valid until the new draft has replaced it.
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
                project_id, StudioAnalysisEvidence, ANALYSIS_CROPS_DIRNAME, EVIDENCE_FILENAME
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

    @contextmanager
    def work_dir(self, project_id: UUID) -> Iterator[Path]:
        """Provide an empty folder for the files of one analysis and delete it afterwards.

        Raises:
            StudioProjectStorageError: The folder is a link or cannot be created.
        """
        path = self._projects.own_path(project_id, ANALYSIS_TMP_DIRNAME)
        shutil.rmtree(path, ignore_errors=True)
        try:
            path.mkdir(exist_ok=True)
        except OSError as exc:
            raise StudioProjectStorageError(
                f"The analysis folder of project '{project_id}' cannot be created: {exc.strerror}."
            ) from exc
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
    ) -> None:
        """Replace the draft of a project by the result of a new analysis.

        Args:
            draft: New draft; it names the project.
            evidence: Evidence of the draft.
            crop_sheets: Folder with the new crop sheets, on the drive of the project; they are
                moved.
            change: Returns the project with the new analysis state.

        Raises:
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The files cannot be written; the old draft stays in use.
        """
        project_id = draft.project_id
        with self._projects.locked():
            self._projects.get(project_id)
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
            self._write(draft, evidence)
            self._projects.update(project_id, change)
            self._delete_old_crop_sheets(draft)

    def save_revision(
        self, draft: StudioAnalysisDraft, evidence: StudioAnalysisEvidence | None = None
    ) -> StudioAnalysisDraft:
        """Replace a draft by its next revision.

        Args:
            draft: Changed copy of the stored draft, still with the stored revision.
            evidence: Evidence of the draft, if that has changed too.

        Returns:
            The draft as saved.

        Raises:
            StudioProjectBusyError: The stored draft is not the one that was changed any more.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The files cannot be read or written.
        """
        with self._projects.locked():
            is_analysed = self._projects.get(draft.project_id).analysis_state.is_active
            stored = self._read(draft.project_id, _DraftVersion, DRAFT_FILENAME)
            changed = _DraftVersion(draft_id=draft.draft_id, revision=draft.revision)
            if is_analysed or stored != changed:
                raise StudioProjectBusyError("The draft was changed in the meantime; try again.")
            saved = draft.model_copy(update={"revision": draft.revision + 1})
            self._write(saved, evidence)
            return saved

    def _write(self, draft: StudioAnalysisDraft, evidence: StudioAnalysisEvidence | None) -> None:
        if evidence is not None:
            self._projects.write_own_file(
                draft.project_id, _to_json(evidence), ANALYSIS_CROPS_DIRNAME, EVIDENCE_FILENAME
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

    def _delete_old_crop_sheets(self, draft: StudioAnalysisDraft) -> None:
        """Delete the sheets of earlier drafts; what cannot be deleted now is deleted later."""
        used = {
            crop_sheet_name(event.id, is_retry=is_retry)
            for event in draft.events
            for is_retry in (False, True)
        }
        try:
            crops = self._projects.own_path(draft.project_id, ANALYSIS_CROPS_DIRNAME)
            for entry in crops.iterdir():
                if is_crop_sheet_name(entry.name) and entry.name not in used:
                    entry.unlink()
        except (OSError, StudioError) as exc:
            logger.warning(
                "Old crop sheets of Studio project %s are still there: %s", draft.project_id, exc
            )


def _belong_together(draft: StudioAnalysisDraft, evidence: StudioAnalysisEvidence) -> bool:
    return evidence.draft_id == draft.draft_id and [item.event_id for item in evidence.events] == [
        event.id for event in draft.events
    ]


def _to_json(document: CamelCaseModel) -> bytes:
    return document.model_dump_json(by_alias=True, indent=2).encode("utf-8")
