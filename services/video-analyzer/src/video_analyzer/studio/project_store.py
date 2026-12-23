"""Match Studio projects on the local disk: one folder per project, written atomically."""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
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
_REVIEW_VIDEO_STEM = "match_review_1080p"
REVIEW_VIDEO_FILENAME = f"{_REVIEW_VIDEO_STEM}.mp4"
STITCH_TMP_DIRNAME = "_stitch_tmp"
INTERRUPTED_STITCH_MESSAGE = "Stitch was interrupted by a service restart; start stitch again."
_DELETED_DIR_PREFIX = ".deleted-"
_OWN_NAMES = frozenset({PROJECT_FILENAME, REVIEW_VIDEO_FILENAME, STITCH_TMP_DIRNAME})
_UNIQUE_PART = "[0-9a-f]{32}"
_TEMP_PROJECT_PATTERN = re.compile(rf"\.{re.escape(PROJECT_FILENAME)}\.{_UNIQUE_PART}\.tmp")
# The name of a new review video until it has replaced the old one.
_UNIQUE_REVIEW_PATTERN = re.compile(rf"{_REVIEW_VIDEO_STEM}\.{_UNIQUE_PART}\.mp4")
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

    def publish_review(self, project_id: UUID, video: Path, change: ProjectChange) -> None:
        """Make ``video`` the review video and save the stitch state that describes it.

        The new video first gets a unique name. The project file names the video in use, so saving
        it switches the video and its segment map in one step. Whatever fails before that step
        leaves the old pair in use.

        Args:
            project_id: Project that was stitched.
            video: Finished video on the drive of the project; it is moved.
            change: Returns the project with the new stitch state.

        Raises:
            OSError: The video cannot be moved.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The project cannot be read or written.
        """
        name = f"{_REVIEW_VIDEO_STEM}.{uuid4().hex}.mp4"
        with self._lock:
            new_video = self._own_path(project_id, name)
            _replace_with_retry(video, new_video)
            try:
                project = self.update(
                    project_id,
                    lambda current: change(current).with_stitch(review_video_filename=name),
                )
            except StudioError:
                with suppress(OSError):
                    new_video.unlink()
                raise
            self._tidy_review(project)

    def review_video(self, project: StudioProject) -> Path | None:
        """Return the file of the review video, or ``None`` when the project has none.

        Raises:
            StudioProjectStorageError: The file is a link.
        """
        name = project.stitch_state.review_video_filename
        if name is None:
            return None
        # The video has the usual name already if only that could not be saved after renaming it.
        for candidate in (name, REVIEW_VIDEO_FILENAME):
            path = self._own_path(project.project_id, candidate)
            if path.is_file():
                return path
        return None

    def delete(self, project_id: UUID) -> None:
        """Delete a project with its review video; source clips are never touched.

        Raises:
            StudioProjectBusyError: The project is being stitched, one of its files is open, or
                somebody stored other files, such as source clips, in its folder.
            StudioProjectNotFoundError: The project does not exist.
        """
        with self._lock:
            project: StudioProject | None = None
            with suppress(StudioProjectStorageError):  # An unreadable project is deletable.
                project = self._load(project_id)
            if project is not None and project.stitch_state.is_active:
                raise StudioProjectBusyError("The project is being stitched; cancel that first.")
            directory = self.project_dir(project_id)
            _require_only_own_files(directory, project)
            # Renaming is all or nothing, so an open file can never leave half a project behind.
            trash = self._root / f"{_DELETED_DIR_PREFIX}{uuid4().hex}"
            try:
                os.replace(directory, trash)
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

    def stitch_tmp_dir(self, project_id: UUID) -> Path:
        """Return the folder for the temp files of a stitch, which may not exist yet.

        Raises:
            StudioProjectStorageError: The folder is a link.
        """
        return self._own_path(project_id, STITCH_TMP_DIRNAME)

    def _own_path(self, project_id: UUID, name: str) -> Path:
        """Return a file or folder directly inside a project folder.

        Raises:
            StudioProjectStorageError: It is a link; following it could change foreign files.
        """
        directory = self.project_dir(project_id)
        path = directory / name
        if path.resolve() != path or path.parent != directory:
            raise StudioProjectStorageError(
                f"'{name}' of project '{project_id}' is a link or lies outside its folder."
            )
        return path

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
                self._tidy_review(self.recover_interrupted_stitch(project_id))
            except StudioError as exc:
                logger.warning("Studio project %s was not recovered: %s", project_id, exc)

    def _tidy_review(self, project: StudioProject) -> None:
        """Give the review video its usual name and delete the videos that it replaced.

        A clip of the project is never touched, whatever its name is. This is only housekeeping:
        problems are logged, and the next stitch or start tries again.
        """
        try:
            name = self._rename_review(project)
            for entry in self.project_dir(project.project_id).iterdir():
                is_old_review = entry.name != name and _UNIQUE_REVIEW_PATTERN.fullmatch(entry.name)
                if is_old_review and not _is_source_clip(project, entry):
                    entry.unlink()
        except (OSError, StudioError) as exc:
            logger.warning(
                "Old review videos of Studio project %s are still there: %s",
                project.project_id,
                exc,
            )

    def _rename_review(self, project: StudioProject) -> str | None:
        """Try to give the review video its usual name; return the name that it has now."""
        name = project.stitch_state.review_video_filename
        if name is None or name == REVIEW_VIDEO_FILENAME:
            return name
        source = self._own_path(project.project_id, name)
        destination = source.with_name(REVIEW_VIDEO_FILENAME)
        if _is_source_clip(project, destination):
            return name  # The match was stitched from an older review video.
        try:
            # The file is missing if the service stopped right after renaming it.
            with suppress(FileNotFoundError):
                _replace_with_retry(source, destination)
        except PermissionError:
            return name  # On Windows a player still has the old video open.
        self.update(
            project.project_id,
            lambda current: current.with_stitch(review_video_filename=REVIEW_VIDEO_FILENAME),
        )
        return REVIEW_VIDEO_FILENAME

    def _project_ids(self) -> Iterator[UUID]:
        """Yield the ids of all project folders; anything else in the root folder is ignored."""
        if not self._root.is_dir():
            return
        for entry in self._root.iterdir():
            try:
                project_id = UUID(entry.name)
            except ValueError:
                continue
            if entry.name == str(project_id) and (entry / PROJECT_FILENAME).is_file():
                yield project_id

    def _load(self, project_id: UUID) -> StudioProject:
        path = self._own_path(project_id, PROJECT_FILENAME)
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
            _write_atomically(self._own_path(project.project_id, PROJECT_FILENAME), document)
        except OSError as exc:
            raise StudioProjectStorageError(
                f"Project '{project.project_id}' cannot be saved: {exc.strerror}."
            ) from exc


def mark_stitch_interrupted(project: StudioProject) -> StudioProject:
    """Fail the active stitch of a process that stopped; an older review video stays available."""
    return project.with_stitch(
        status="failed", stage="failed", error_message=INTERRUPTED_STITCH_MESSAGE
    )


def _not_found(project_id: UUID) -> StudioProjectNotFoundError:
    return StudioProjectNotFoundError(f"Studio project '{project_id}' was not found.")


def _is_own_name(name: str) -> bool:
    """Whether the service itself creates files or folders of this name in a project folder."""
    patterns = (_TEMP_PROJECT_PATTERN, _UNIQUE_REVIEW_PATTERN)
    return name in _OWN_NAMES or any(pattern.fullmatch(name) for pattern in patterns)


def _is_source_clip(project: StudioProject, path: Path) -> bool:
    """Whether ``path`` is a clip of the project or one that its review video was made of."""
    sources = {clip.local_path for clip in project.period_clips}
    if project.stitch_state.segment_map is not None:
        sources |= {segment.source_path for segment in project.stitch_state.segment_map.segments}
    return path.exists() and any(
        Path(source).exists() and path.samefile(source) for source in sources
    )


def _require_only_own_files(directory: Path, project: StudioProject | None) -> None:
    """Refuse to delete a folder in which somebody stored other files, maybe the only copy."""
    foreign = [
        entry.name
        for entry in directory.iterdir()
        if not _is_own_name(entry.name) or (project is not None and _is_source_clip(project, entry))
    ]
    if foreign:
        raise StudioProjectBusyError(
            f"The project folder also contains other files: {', '.join(sorted(foreign))}. "
            "Move them away and retry."
        )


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
    if changes.get("mode", project.mode) != project.mode:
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
