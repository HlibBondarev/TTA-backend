"""Match Studio projects on the local disk: one folder per project, written atomically."""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import ValidationError

from video_analyzer.studio.errors import (
    StudioError,
    StudioProjectBusyError,
    StudioProjectNotFoundError,
    StudioProjectStorageError,
)
from video_analyzer.studio.project_models import (
    StudioPeriodClip,
    StudioProject,
    StudioProjectContent,
    StudioProjectPatchRequest,
    StudioProjectSummary,
    StudioSegmentMap,
)

logger = logging.getLogger(__name__)

PROJECT_FILENAME = "studio_project.json"
REVIEW_VIDEO_FILENAME = "match_review_1080p.mp4"
STITCH_TMP_DIRNAME = "_stitch_tmp"
INTERRUPTED_STITCH_MESSAGE = "Stitch was interrupted by a service restart; start stitch again."
_DELETED_DIR_PREFIX = ".deleted-"
# On Windows an antivirus or indexer can hold a file for a moment and block its replacement.
_REPLACE_ATTEMPTS = 10
_REPLACE_RETRY_SEC = 0.05

ProjectChange = Callable[[StudioProject], StudioProject]


class StudioProjectStore:
    """Thread-safe store of Match Studio projects under one root folder.

    Every change is a read-modify-write under a lock, and the project file is replaced atomically,
    so a crash leaves either the old or the new version. Only one service process may use a root
    folder at a time.
    """

    def __init__(self, root: Path, *, recover_interrupted: bool = True) -> None:
        """Open the store; the root folder is created with the first project.

        Args:
            root: Folder holding one sub-folder per project.
            recover_interrupted: Mark stitches left queued or processing by a previous process as
                failed. Disable it next to a running service, whose stitches are still alive.
        """
        self._root = root.resolve()
        self._lock = threading.RLock()
        if recover_interrupted:
            self._recover_after_restart()

    def create(
        self, content: StudioProjectContent, project_id: UUID | None = None
    ) -> StudioProject:
        """Store a new project.

        Args:
            content: Validated project data.
            project_id: Id of the new project; random when omitted.

        Raises:
            StudioProjectBusyError: A project with this id already exists.
            StudioProjectStorageError: The project cannot be written.
        """
        now = datetime.now(UTC)
        values = {name: getattr(content, name) for name in StudioProjectContent.model_fields}
        project = StudioProject(
            **values,
            project_id=project_id or uuid4(),
            match_id=content.studio_snapshot.match.id,
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            directory = self.project_dir(project.project_id)
            if (directory / PROJECT_FILENAME).exists():
                raise StudioProjectBusyError(f"Project '{project.project_id}' already exists.")
            self._save(project)
        return project

    def get(self, project_id: UUID) -> StudioProject:
        """Return a stored project.

        Raises:
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The project file cannot be read.
        """
        with self._lock:
            return self._load(project_id)

    def list_summaries(self) -> list[StudioProjectSummary]:
        """Return all readable projects, the most recently updated first."""
        summaries: list[StudioProjectSummary] = []
        with self._lock:
            for project_id in self._project_ids():
                try:
                    summaries.append(StudioProjectSummary.from_project(self._load(project_id)))
                except StudioError as exc:
                    logger.warning("Studio project %s is not listed: %s", project_id, exc)
        return sorted(summaries, key=lambda summary: summary.updated_at, reverse=True)

    def update(self, project_id: UUID, change: ProjectChange) -> StudioProject:
        """Apply ``change`` to the stored project and save the result as one atomic step.

        Args:
            project_id: Project to change.
            change: Returns the changed project; whatever it raises leaves the project untouched.

        Raises:
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The project cannot be read or written.
        """
        with self._lock:
            changed = change(self._load(project_id))
            project = changed.model_copy(update={"updated_at": datetime.now(UTC)})
            self._save(project)
            return project

    def patch(self, project_id: UUID, patch: StudioProjectPatchRequest) -> StudioProject:
        """Merge the fields present in ``patch`` and validate the project as a whole.

        New period clips mark an existing review video as stale.

        Raises:
            pydantic.ValidationError: The merged project is inconsistent.
            StudioProjectBusyError: The clips would change during a stitch.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The project cannot be read or written.
        """
        return self.update(project_id, lambda project: _apply_patch(project, patch))

    def delete(self, project_id: UUID) -> None:
        """Delete a project with its review video; source clips are never touched.

        Raises:
            StudioProjectBusyError: The project is being stitched or one of its files is open.
            StudioProjectNotFoundError: The project does not exist.
        """
        with self._lock:
            try:
                is_stitching = self._load(project_id).stitch_state.is_active
            except StudioProjectStorageError:
                is_stitching = False  # An unreadable project must still be deletable.
            if is_stitching:
                raise StudioProjectBusyError("The project is being stitched; cancel that first.")
            # Renaming is all or nothing, so an open file can never leave half a project behind.
            trash = self._root / f"{_DELETED_DIR_PREFIX}{uuid4().hex}"
            try:
                os.replace(self.project_dir(project_id), trash)
            except PermissionError as exc:
                raise StudioProjectBusyError(
                    "A file of the project is in use, e.g. by a video player. Close it and retry."
                ) from exc
        shutil.rmtree(trash, ignore_errors=True)

    def project_dir(self, project_id: UUID) -> Path:
        """Return the folder of a project, which is always inside the root folder.

        Raises:
            StudioProjectNotFoundError: The folder is a link that leads out of the root folder.
        """
        directory = (self._root / str(UUID(str(project_id)))).resolve()
        if not directory.is_relative_to(self._root):
            raise _not_found(project_id)
        return directory

    def review_video_path(self, project_id: UUID) -> Path:
        """Return where the stitched review video of a project is stored."""
        return self.project_dir(project_id) / REVIEW_VIDEO_FILENAME

    def recover_interrupted_stitch(self, project_id: UUID) -> StudioProject:
        """Mark a stitch that no process works on any more as failed and drop its temp files."""
        with self._lock:
            project = self._load(project_id)
            if not project.stitch_state.is_active:
                return project
            shutil.rmtree(self.project_dir(project_id) / STITCH_TMP_DIRNAME, ignore_errors=True)
            return self.update(project_id, mark_stitch_interrupted)

    def _recover_after_restart(self) -> None:
        for leftover in self._root.glob(f"{_DELETED_DIR_PREFIX}*"):
            shutil.rmtree(leftover, ignore_errors=True)
        for project_id in self._project_ids():
            try:
                self.recover_interrupted_stitch(project_id)
            except StudioError as exc:
                logger.warning("Studio project %s was not recovered: %s", project_id, exc)

    def _project_ids(self) -> Iterator[UUID]:
        """Yield the ids of all project folders; anything else in the root folder is ignored."""
        if not self._root.is_dir():
            return
        for entry in list(self._root.iterdir()):
            try:
                project_id = UUID(entry.name)
            except ValueError:
                continue
            if entry.name == str(project_id) and (entry / PROJECT_FILENAME).is_file():
                yield project_id

    def _load(self, project_id: UUID) -> StudioProject:
        path = self.project_dir(project_id) / PROJECT_FILENAME
        try:
            project = StudioProject.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            raise _not_found(project_id) from None
        except OSError as exc:
            raise StudioProjectStorageError(
                f"Project '{project_id}' cannot be read: {exc.strerror}."
            ) from exc
        except ValidationError as exc:
            raise StudioProjectStorageError(
                f"The file of project '{project_id}' is damaged or has an unsupported version."
            ) from exc
        if project.project_id != project_id:
            raise StudioProjectStorageError(
                f"The folder of project '{project_id}' contains project '{project.project_id}'."
            )
        return project

    def _save(self, project: StudioProject) -> None:
        directory = self.project_dir(project.project_id)
        document = project.model_dump_json(by_alias=True, indent=2).encode("utf-8")
        try:
            directory.mkdir(parents=True, exist_ok=True)
            _write_atomically(directory / PROJECT_FILENAME, document)
        except OSError as exc:
            raise StudioProjectStorageError(
                f"Project '{project.project_id}' cannot be saved: {exc.strerror}."
            ) from exc


def mark_stitch_interrupted(project: StudioProject) -> StudioProject:
    """Fail the active stitch of a process that stopped.

    An older review video stays available but counts as stale: the process may have stopped right
    after replacing it.
    """
    return project.with_stitch(
        status="failed",
        stage="failed",
        error_message=INTERRUPTED_STITCH_MESSAGE,
        is_stale=project.stitch_state.segment_map is not None,
    )


def _not_found(project_id: UUID) -> StudioProjectNotFoundError:
    return StudioProjectNotFoundError(f"Studio project '{project_id}' was not found.")


def _write_atomically(path: Path, data: bytes) -> None:
    """Write through a temp file in the same folder, so readers never see a partial file."""
    temp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temp_path.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _replace_with_retry(source: Path, destination: Path) -> None:
    for _ in range(_REPLACE_ATTEMPTS - 1):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            time.sleep(_REPLACE_RETRY_SEC)
    os.replace(source, destination)


def _apply_patch(project: StudioProject, patch: StudioProjectPatchRequest) -> StudioProject:
    changes = {name: getattr(patch, name) for name in patch.model_fields_set}
    changes_clips = "period_clips" in changes
    if changes_clips and project.stitch_state.is_active:
        raise StudioProjectBusyError("periodClips cannot change while the project is stitched.")
    if "mode" in changes:
        # The stored side belongs to the old mode.
        changes.setdefault("single_team_side", None)
    current = {name: getattr(project, name) for name in StudioProject.model_fields}
    patched = StudioProject.model_validate(current | changes)
    segment_map = patched.stitch_state.segment_map
    has_review = changes_clips and segment_map is not None
    if has_review and not _is_made_from(segment_map, patched.period_clips):
        return patched.with_stitch(is_stale=True)
    return patched


def _is_made_from(segment_map: StudioSegmentMap, clips: list[StudioPeriodClip]) -> bool:
    """Whether the review video was stitched from exactly these files in this order."""
    stitched = [
        (segment.clip_id, segment.period_number, segment.order_in_period, segment.source_path)
        for segment in segment_map.segments
    ]
    return stitched == [
        (clip.clip_id, clip.period_number, clip.order_in_period, clip.local_path) for clip in clips
    ]
