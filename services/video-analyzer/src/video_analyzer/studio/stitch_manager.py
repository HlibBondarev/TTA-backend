"""Stitches the period clips of projects in the background."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from functools import partial
from uuid import UUID

from video_analyzer.studio.errors import StudioProjectBusyError
from video_analyzer.studio.job_manager import COMPLETE_PERCENT, StudioJobKind, StudioJobManager
from video_analyzer.studio.project_models import StudioPeriodClip, StudioProject
from video_analyzer.studio.project_store import (
    StudioProjectStore,
    mark_analysis_stale,
    mark_stitch_interrupted,
)
from video_analyzer.studio.stitcher import StitchResult, StudioStitcher, require_source_files

_STITCH = StudioJobKind(
    name="stitch",
    doing="stitching",
    done="stitched",
    command="studio-stitch",
    state_of=lambda project: project.stitch_state,
    with_state=StudioProject.with_stitch,
    mark_interrupted=mark_stitch_interrupted,
)


class StudioStitchManager(StudioJobManager):
    """Queues stitches on a single worker thread."""

    def __init__(self, store: StudioProjectStore, stitcher: StudioStitcher) -> None:
        super().__init__(store, _STITCH)
        self._stitcher = stitcher

    def start(self, project_id: UUID) -> StudioProject:
        """Queue a stitch of the project's period clips.

        Returns:
            The project with its stitch state set to ``queued``.

        Raises:
            StudioNoClipsError: The project has no clips.
            StudioProjectBusyError: The project is already stitched or analysed, the service is
                stopping, or a source clip lies in a temp folder of the service.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The project cannot be read or written.
            StudioSourceMissingError: A source file does not exist.
        """
        return self._enqueue(project_id, _require_stitchable, self._stitch)

    def _stitch(self, project_id: UUID, cancel_event: threading.Event) -> None:
        with self._stitcher.stitch(
            self._store.get(project_id).period_clips,
            self._store.stitch_tmp_dir(project_id),
            on_probed=partial(self._save_probed_clips, project_id),
            on_progress=partial(self._save_progress, project_id),
            cancel_event=cancel_event,
        ) as result:
            self._store.publish_review(
                project_id, result.video, partial(_mark_completed, result=result)
            )

    def _save_probed_clips(self, project_id: UUID, clips: list[StudioPeriodClip]) -> None:
        # The clips cannot be patched during a stitch, so nothing newer is overwritten here.
        self._store.update(
            project_id, lambda project: project.model_copy(update={"period_clips": clips})
        )


def _require_stitchable(project: StudioProject) -> None:
    if project.analysis_state.is_active:
        raise StudioProjectBusyError("The project is being analysed; cancel that first.")
    require_source_files(project.period_clips)


def _mark_completed(project: StudioProject, result: StitchResult) -> StudioProject:
    # The draft belongs to the previous review video.
    return mark_analysis_stale(project).with_stitch(
        status="completed",
        stage="completed",
        progress_percent=COMPLETE_PERCENT,
        completed_at=datetime.now(UTC),
        review_video_probe=result.review_video_probe,
        segment_map=result.segment_map,
        is_stale=False,
    )
