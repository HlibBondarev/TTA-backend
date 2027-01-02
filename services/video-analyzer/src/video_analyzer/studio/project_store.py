"""Match Studio projects on the local disk: one folder per project, written atomically."""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import ValidationError

from video_analyzer.studio.batch_state import StudioBatchState
from video_analyzer.studio.draft_models import StudioDraftVersion
from video_analyzer.studio.errors import (
    StudioError,
    StudioProjectBusyError,
    StudioProjectNotFoundError,
    StudioProjectStorageError,
)
from video_analyzer.studio.project_files import (
    ANALYSIS_CROPS_DIRNAME,
    ANALYSIS_TMP_DIRNAME,
    BATCH_STATE_FILENAME,
    DRAFT_FILENAME,
    PASS1_CACHE_DIRNAME,
    PROJECT_FILENAME,
    REVIEW_VIDEO_FILENAME,
    STITCH_TMP_DIRNAME,
    evidence_name,
    is_own_cache_name,
    is_own_crops_name,
    is_own_name,
    is_unique_review_name,
    temp_name,
    unique_review_name,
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

INTERRUPTED_STITCH_MESSAGE = "Stitch was interrupted by a service restart; start stitch again."
INTERRUPTED_ANALYSIS_MESSAGE = (
    "Analysis was interrupted by a service restart; start analysis again."
)
_DELETED_DIR_PREFIX = ".deleted-"
# Folders of the service in which somebody may have put other files, and how to tell them apart.
_SHARED_FOLDERS: tuple[tuple[str, Callable[[str], bool]], ...] = (
    (ANALYSIS_CROPS_DIRNAME, is_own_crops_name),
    (PASS1_CACHE_DIRNAME, is_own_cache_name),
)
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
            recover_interrupted: Mark stitches and analyses left queued or processing by a
                previous process as failed, except for analyses that wait for Gemini batch jobs.
                Disable it next to a running service, whose jobs are still alive.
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

        New period clips mark an existing review video as stale. A new protocol, lineup or team
        mode marks an existing analysis draft as stale.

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
        leaves the old pair in use. Every video gets an id of its own, because another video may
        have an equal segment map.

        Args:
            project_id: Project that was stitched.
            video: Finished video on the drive of the project; it is moved.
            change: Returns the project with the new stitch state.

        Raises:
            OSError: The video cannot be moved.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The project cannot be read or written.
        """
        name = unique_review_name()
        with self._lock:
            new_video = self.own_path(project_id, name)
            replace_with_retry(video, new_video)
            try:
                project = self.update(
                    project_id,
                    # The moments of the hints belong to the old video.
                    lambda current: (
                        change(current)
                        .with_stitch(review_video_filename=name, stitch_id=uuid4())
                        .model_copy(update={"reentry_activity_hints": []})
                    ),
                )
            except StudioError:
                with suppress(OSError):
                    new_video.unlink()
                raise
            self._tidy_review(project)
            # Its answers are about the old video.
            self.drop_pass1_cache(project_id)

    def drop_pass1_cache(self, project_id: UUID, keep: Collection[str] = ()) -> None:
        """Delete stored Pass 1 answers that no analysis needs any more.

        A foreign file or a source clip in the folder is never touched. This is only housekeeping:
        problems are logged, and the next analysis tries again.

        Args:
            project_id: Project that the answers belong to.
            keep: Names of answers that are still needed; without any, the folder goes as well.
        """
        try:
            folder = self.own_path(project_id, PASS1_CACHE_DIRNAME)
            if not folder.is_dir():
                return
            project = self.get(project_id)
            for entry in sorted(folder.iterdir()):
                is_unused = is_own_cache_name(entry.name) and entry.name not in keep
                if is_unused and not is_source_clip(project, entry):
                    entry.unlink()
            if not keep and next(folder.iterdir(), None) is None:
                folder.rmdir()
        except (OSError, StudioError) as exc:
            logger.warning(
                "Old Pass 1 answers of Studio project %s are still there: %s", project_id, exc
            )

    def batch_state(self, project_id: UUID) -> StudioBatchState | None:
        """Return the Gemini batch jobs of an unfinished analysis.

        Returns:
            ``None`` if there are none, or if the file is damaged.

        Raises:
            StudioProjectStorageError: The file is a link or cannot be read right now. There may
                be jobs that are still running, so nobody may submit the same requests again.
        """
        try:
            data = self.own_path(project_id, BATCH_STATE_FILENAME).read_bytes()
            return StudioBatchState.model_validate_json(data)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StudioProjectStorageError(
                f"'{BATCH_STATE_FILENAME}' of project '{project_id}' cannot be read: "
                f"{exc.strerror}. Its Gemini batch jobs may still be running."
            ) from exc
        except ValidationError:
            logger.warning(
                "The batch jobs of Studio project %s are not known any more: the file is damaged.",
                project_id,
            )
            return None

    def save_batch_state(self, project_id: UUID, state: StudioBatchState) -> None:
        """Remember the Gemini batch jobs of an analysis until :meth:`drop_batch_state`.

        Raises:
            StudioProjectStorageError: The file is a link or cannot be written.
        """
        document = state.model_dump_json(by_alias=True, indent=2)
        self.write_own_file(project_id, document.encode("utf-8"), BATCH_STATE_FILENAME)

    def drop_batch_state(self, project_id: UUID) -> None:
        """Forget the Gemini batch jobs of a project.

        Raises:
            StudioProjectStorageError: The file is a link or cannot be deleted.
        """
        path = self.own_path(project_id, BATCH_STATE_FILENAME)
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise StudioProjectStorageError(
                f"'{path.name}' of project '{project_id}' cannot be deleted: {exc.strerror}."
            ) from exc

    def is_waiting_for_batch(self, project_id: UUID) -> bool:
        """Whether the active analysis of a project can go on with its Gemini batch jobs.

        If the jobs cannot be read right now, there may be some. Then it takes the attempt to go
        on, which fails with the reason, to tell.

        Raises:
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The project cannot be read.
        """
        with self._lock:
            if not self._load(project_id).analysis_state.is_active_batch:
                return False
            try:
                state = self.batch_state(project_id)
            except StudioProjectStorageError as exc:
                logger.warning("Studio project %s may wait for batch jobs: %s", project_id, exc)
                return True
            return state is not None and state.is_resumable

    def waiting_for_batch(self) -> list[UUID]:
        """Return the projects whose analysis can go on, see :meth:`is_waiting_for_batch`."""
        found: list[UUID] = []
        for project_id in self._project_ids():
            with suppress(StudioError):  # An unreadable project was already logged at the start.
                if self.is_waiting_for_batch(project_id):
                    found.append(project_id)
        return found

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
            path = self.own_path(project.project_id, candidate)
            if path.is_file():
                return path
        return None

    def delete(self, project_id: UUID) -> None:
        """Delete a project with its review video and its analysis, never the source clips.

        Raises:
            StudioProjectBusyError: The project is being stitched or analysed, one of its files is
                open, or somebody stored other files, such as source clips, in its folder.
            StudioProjectNotFoundError: The project does not exist.
        """
        with self._lock:
            project: StudioProject | None = None
            with suppress(StudioProjectStorageError):  # An unreadable project is deletable.
                project = self._load(project_id)
            if project is not None:
                _require_no_active_job(project)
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
        return self.own_path(project_id, STITCH_TMP_DIRNAME)

    def require_safe_clips(self, project: StudioProject) -> None:
        """Refuse a job as long as a source clip lies in a temp folder, because jobs empty them.

        Raises:
            StudioProjectBusyError: There is such a clip.
        """
        directory = self.project_dir(project.project_id)
        clips = [
            clip
            for name in (STITCH_TMP_DIRNAME, ANALYSIS_TMP_DIRNAME)
            for clip in _source_clips_in(directory / name, project)
        ]
        if clips:
            raise StudioProjectBusyError(
                f"A source clip lies in a temp folder of the service: {clips[0]}. Move it "
                "elsewhere and change its path in the project."
            )

    def own_path(self, project_id: UUID, *names: str) -> Path:
        """Return a file or folder of a project, given by the names that lead to it.

        Raises:
            StudioProjectNotFoundError: See :meth:`project_dir`.
            StudioProjectStorageError: It is a link; following it could change foreign files.
        """
        directory = self.project_dir(project_id)
        path = directory.joinpath(*names)
        if path.parts != (*directory.parts, *names) or path.resolve() != path:
            raise StudioProjectStorageError(
                f"'{'/'.join(names)}' of project '{project_id}' is a link or lies outside its "
                "folder."
            )
        return path

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Keep every other change out while several files of a project are replaced."""
        with self._lock:
            yield

    def write_own_file(self, project_id: UUID, data: bytes, *names: str) -> None:
        """Create or replace a file of a project atomically; its folder must exist.

        Args:
            project_id: Project that the file belongs to.
            data: The whole new content.
            names: Names that lead to the file, see :meth:`own_path`.

        Raises:
            StudioProjectStorageError: The file is a link or cannot be written.
        """
        path = self.own_path(project_id, *names)
        try:
            _write_atomically(path, data)
        except OSError as exc:
            raise StudioProjectStorageError(
                f"'{path.name}' of project '{project_id}' cannot be saved: {exc.strerror}."
            ) from exc

    def recover_interrupted_stitch(self, project_id: UUID) -> StudioProject:
        """Mark a stitch that no process works on any more as failed and drop its temp files."""
        with self._lock:
            project = self._load(project_id)
            if not project.stitch_state.is_active:
                return project
            shutil.rmtree(self.project_dir(project_id) / STITCH_TMP_DIRNAME, ignore_errors=True)
            return self.update(project_id, mark_stitch_interrupted)

    def recover_interrupted_analysis(
        self, project_id: UUID, *, keep_batch: bool = True
    ) -> StudioProject:
        """Mark an analysis that no process works on any more as failed and drop its temp files.

        ``has_draft`` is compared with the files in any case. The service may have stopped right
        after it had saved the draft, or the draft of a failed analysis could not be removed.

        Args:
            project_id: Project to recover.
            keep_batch: Leave an analysis active that only waits for its Gemini batch jobs, so
                that it can be resumed. Their state is kept in any case.
        """
        with self._lock:
            project = self._load(project_id)
            recovered = project.with_analysis(has_draft=self._has_complete_draft(project_id))
            if project.analysis_state.is_active:
                temp_dir = self.project_dir(project_id) / ANALYSIS_TMP_DIRNAME
                shutil.rmtree(temp_dir, ignore_errors=True)
                if not (keep_batch and self.is_waiting_for_batch(project_id)):
                    recovered = mark_analysis_interrupted(recovered)
            return project if recovered == project else self.update(project_id, lambda _: recovered)

    def end_analysis(self, project_id: UUID, outcome: ProjectChange) -> None:
        """Save how an analysis ended without a result.

        Its draft may be there all the same, if the project could not be saved and the draft could
        not be removed after that.

        Args:
            project_id: Analysed project.
            outcome: Returns the project with the final state of the analysis.

        Raises:
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The project cannot be read or written.
        """

        def change(project: StudioProject) -> StudioProject:
            ended = outcome(project)
            has_draft = ended.analysis_state.has_draft or self._has_complete_draft(project_id)
            return ended.with_analysis(has_draft=has_draft)

        self.update(project_id, change)

    def _has_complete_draft(self, project_id: UUID) -> bool:
        """Whether there is a readable draft together with the evidence of the same revision."""
        try:
            draft = self.own_path(project_id, DRAFT_FILENAME).read_bytes()
            version = StudioDraftVersion.model_validate_json(draft)
            name = evidence_name(version.draft_id, version.revision)
            return self.own_path(project_id, ANALYSIS_CROPS_DIRNAME, name).is_file()
        except (OSError, ValidationError, StudioProjectStorageError):
            return False

    def _recover_after_restart(self) -> None:
        for leftover in self._root.glob(f"{_DELETED_DIR_PREFIX}*"):
            shutil.rmtree(leftover, ignore_errors=True)
        for project_id in self._project_ids():
            try:
                self.recover_interrupted_analysis(project_id)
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
                is_old_review = entry.name != name and is_unique_review_name(entry.name)
                if is_old_review and not is_source_clip(project, entry):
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
        source = self.own_path(project.project_id, name)
        destination = source.with_name(REVIEW_VIDEO_FILENAME)
        if is_source_clip(project, destination):
            return name  # The match was stitched from an older review video.
        try:
            # The file is missing if the service stopped right after renaming it.
            with suppress(FileNotFoundError):
                replace_with_retry(source, destination)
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
        path = self.own_path(project_id, PROJECT_FILENAME)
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
            _write_atomically(self.own_path(project.project_id, PROJECT_FILENAME), document)
        except OSError as exc:
            raise StudioProjectStorageError(
                f"Project '{project.project_id}' cannot be saved: {exc.strerror}."
            ) from exc


def mark_stitch_interrupted(project: StudioProject) -> StudioProject:
    """Fail the active stitch of a process that stopped; an older review video stays available."""
    return project.with_stitch(
        status="failed", stage="failed", error_message=INTERRUPTED_STITCH_MESSAGE
    )


def mark_analysis_interrupted(project: StudioProject) -> StudioProject:
    """Fail the active analysis of a process that stopped; an older draft stays available."""
    return project.with_analysis(
        status="failed", stage="failed", error_message=INTERRUPTED_ANALYSIS_MESSAGE
    )


def _not_found(project_id: UUID) -> StudioProjectNotFoundError:
    return StudioProjectNotFoundError(f"Studio project '{project_id}' was not found.")


def _require_no_active_job(project: StudioProject) -> None:
    if project.stitch_state.is_active:
        raise StudioProjectBusyError("The project is being stitched; cancel that first.")
    if project.analysis_state.is_active:
        raise StudioProjectBusyError("The project is being analysed; cancel that first.")


def is_source_clip(project: StudioProject, path: Path) -> bool:
    """Whether ``path`` is a clip of the project or one that its review video was made of."""
    return path.exists() and any(
        Path(source).exists() and path.samefile(source) for source in project.source_paths
    )


def _source_clips_in(folder: Path, project: StudioProject) -> list[Path]:
    """Return the source clips of a project that lie in a folder, at any depth."""
    existing = (path for path in map(Path, project.source_paths) if path.is_file())
    return sorted(clip for clip in {path.resolve() for path in existing} if folder in clip.parents)


def _unknown_files(directory: Path) -> Iterator[Path]:
    """Yield the entries of a project folder that the service did not create."""
    yield from (entry for entry in directory.iterdir() if not is_own_name(entry.name))
    for folder_name, is_own in _SHARED_FOLDERS:
        folder = directory / folder_name
        # Deleting a link removes only the link, so nothing behind it needs protection.
        if folder.is_dir() and folder.resolve() == folder:
            yield from (entry for entry in folder.iterdir() if not is_own(entry.name))


def _require_only_own_files(directory: Path, project: StudioProject | None) -> None:
    """Refuse to delete a folder in which somebody stored other files, maybe the only copy.

    A source clip is such a file whatever its name is, even in a folder of the service.
    """
    foreign = set(_unknown_files(directory))
    if project is not None:
        foreign |= {entry for entry in directory.iterdir() if is_source_clip(project, entry)}
        foreign |= set(_source_clips_in(directory, project))
    if foreign:
        names = sorted(path.relative_to(directory).as_posix() for path in foreign)
        raise StudioProjectBusyError(
            f"The project folder also contains other files: {', '.join(names)}. "
            "Move them away and retry."
        )


def _write_atomically(path: Path, data: bytes) -> None:
    """Write through a temp file in the same folder, so readers never see a partial file."""
    temp_path = path.with_name(temp_name(path.name))
    try:
        with temp_path.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def replace_with_retry(source: Path, destination: Path) -> None:
    """Move a file, waiting a moment for programs that briefly hold one of the two files.

    Raises:
        OSError: The file cannot be moved.
    """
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
    if analysis_inputs(patched) != analysis_inputs(project):
        patched = mark_analysis_stale(patched)
    segment_map = patched.stitch_state.segment_map
    has_review = changes_clips and segment_map is not None
    if has_review and not _is_made_from(segment_map, patched.period_clips):
        return patched.with_stitch(is_stale=True)
    return patched


def analysis_inputs(project: StudioProject) -> tuple[object, ...]:
    """Return what a draft is made from, apart from what a re-attribution takes into account."""
    return (
        project.stitch_state.segment_map,
        project.protocol,
        project.studio_snapshot,
        project.mode,
        project.single_team_side,
    )


def roster_inputs(project: StudioProject) -> tuple[object, ...]:
    """Return what decides who was in the water, and so to whom an event may belong."""
    return (
        project.studio_snapshot,
        project.presences,
        project.goalkeepers_by_period,
        project.home_captain_lineup_id,
        project.guest_captain_lineup_id,
    )


def mark_analysis_stale(project: StudioProject) -> StudioProject:
    """Mark the draft, if there is one, as older than the project data.

    An analysis that is still running compares the data itself when it has finished.
    """
    return project.with_analysis(is_stale=True) if project.analysis_state.has_draft else project


def _is_made_from(segment_map: StudioSegmentMap, clips: list[StudioPeriodClip]) -> bool:
    """Whether the review video was stitched from exactly these files in this order."""
    stitched = [
        (segment.clip_id, segment.period_number, segment.order_in_period, segment.source_path)
        for segment in segment_map.segments
    ]
    return stitched == [
        (clip.clip_id, clip.period_number, clip.order_in_period, clip.local_path) for clip in clips
    ]
