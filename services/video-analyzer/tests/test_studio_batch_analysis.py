"""``executionMode`` "batch": every stage, restarts, cancellation and failures (#291)."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import numpy as np
import pytest
from fastapi.testclient import TestClient
from google.genai import errors, types

from tests.cap_ocr_support import gemini_reply
from tests.protocol_support import CLEAN_ROWS, FakeProtocolParser
from tests.studio_analysis_support import (
    ACTOR_BOX,
    GEMINI_KEY,
    FakeAnalysisFFmpeg,
    FakeCapResolver,
    FakeDetector,
    FakeVision,
    MezzanineFFmpeg,
    app_settings,
    film,
    period_map,
    protocol_of,
    recordings_of,
    vision_of,
)
from tests.studio_batch_support import (
    ANSWER_TOKENS,
    PROMPT_TOKENS,
    MatchGemini,
    Reply,
    key_of,
)
from tests.studio_workspace import FakeStudio, two_steals
from tests.test_orchestrator_and_api import _build_mock_orchestrator
from video_analyzer import cli_studio, cli_studio_analysis
from video_analyzer.api.app import create_app
from video_analyzer.cli import main as cli_main
from video_analyzer.config import INTERNAL_API_KEY_HEADER
from video_analyzer.detectors.base import CanonicalRole, Detection
from video_analyzer.gemini.batch_client import GeminiBatchClient, partition_requests
from video_analyzer.gemini.resilience import GeminiResilience
from video_analyzer.media.ffmpeg_client import FFmpegClient
from video_analyzer.pass2.cap_resolver import CapResolverFactory, GeminiCropGridCapResolver
from video_analyzer.schemas.request import AnalysisOptions
from video_analyzer.studio import batch_session, services
from video_analyzer.studio.batch_state import StudioBatchState, unique_keys
from video_analyzer.studio.draft_models import StudioAnalysisDraft, StudioAnalyzeRequest
from video_analyzer.studio.dual_vision import GeminiDualPass1Analyzer
from video_analyzer.studio.errors import (
    StudioAnalysisUnavailableError,
    StudioProjectBusyError,
    StudioProjectStorageError,
)
from video_analyzer.studio.job_manager import StudioJobManager
from video_analyzer.studio.project_files import (
    BATCH_STATE_FILENAME,
    PASS1_CACHE_DIRNAME,
    REVIEW_VIDEO_FILENAME,
)
from video_analyzer.studio.project_models import StudioAnalysisState
from video_analyzer.studio.project_store import (
    INTERRUPTED_ANALYSIS_MESSAGE,
    StudioProjectStore,
)
from video_analyzer.studio.protocol_refiner import ProtocolRefiner, RefinementOptions
from video_analyzer.studio.row_locator import GeminiRowLocator

BATCH = StudioAnalyzeRequest(execution_mode="batch")
WITHOUT_PASS2 = StudioAnalyzeRequest(execution_mode="batch", skip_pass2=True)
WAIT_SEC = 20.0
POLL_SEC = 0.002
REFUSED = types.JobError(code=3, message="The video cannot be read")
RUNNER_UP_BOX = (ACTOR_BOX[2] + 0.01, ACTOR_BOX[1], 2 * ACTOR_BOX[2] - ACTOR_BOX[0], ACTOR_BOX[3])


class BatchStudio(FakeStudio):
    """A studio whose stages really build Gemini requests, for a Gemini that only takes jobs."""

    def __init__(self, root: Path, gemini: MatchGemini, **options: Any) -> None:
        names = app_settings()
        prompt_mode = options.get("pass2_cap_ocr_prompt_mode", names.pass2_cap_ocr_prompt_mode)
        prompt_settings = app_settings(pass2_cap_ocr_prompt_mode=prompt_mode)
        self.gemini = gemini
        self.root = root
        self.options = options
        super().__init__(
            root,
            GeminiDualPass1Analyzer(
                GEMINI_KEY,
                names.gemini_pass1_model,
                client=gemini,
                resilience=GeminiResilience("pass1", names.gemini_pass1_model),
            ),
            GeminiCropGridCapResolver(
                GEMINI_KEY,
                names.gemini_pass2_model,
                client=gemini,
                prompt_builder=CapResolverFactory.prompt_builder_for(prompt_settings),
            ),
            gemini.ffmpeg,
            GeminiBatchClient(
                GEMINI_KEY, client=gemini, poll_interval_sec=POLL_SEC, retry_base_sec=POLL_SEC
            ),
            **options,
        )

    def restarted(self, **options: Any) -> BatchStudio:
        """Return the same workspace in the next process, with its analyses not resumed yet."""
        return BatchStudio(self.root, self.gemini, **(self.options | options))

    def start(self, project_id: UUID, request: StudioAnalyzeRequest = BATCH) -> None:
        self.manager.start(project_id, request)

    def known_jobs(self, project_id: UUID) -> list[str]:
        """Return the names of the jobs that the project remembers."""
        state = self.store.batch_state(project_id)
        return [job.batch_job_name for job in state.jobs] if state is not None else []

    def wait_until_held(self, stage: str, count: int = 1) -> None:
        """Wait until the analysis waits for the last of ``count`` jobs of a held stage."""
        for _ in range(int(WAIT_SEC / POLL_SEC)):
            held = [job for job in self.gemini.jobs.values() if job.stage == stage]
            if len(held) == count and held[-1].polls > 0:
                return
            self.gemini.polled.wait(POLL_SEC)
            self.gemini.polled.clear()
        raise AssertionError(f"The {stage} job was never looked at.")

    def analysis_state(self, project_id: UUID) -> StudioAnalysisState:
        return self.store.get(project_id).analysis_state

    def state_file(self, project_id: UUID) -> Path:
        return self.store.project_dir(project_id) / BATCH_STATE_FILENAME


class CrowdedDetector(FakeDetector):
    """Sees a second white player next to every acting one."""

    def detect(self, frame_bgr: np.ndarray) -> list[Detection]:
        height, width = frame_bgr.shape[:2]
        left, top, right, bottom = RUNNER_UP_BOX
        box = (left * width, top * height, right * width, bottom * height)
        runner_up = Detection(box, 0.9, CanonicalRole.PLAYER, "White Player")
        return [*super().detect(frame_bgr), runner_up]


Build = Callable[..., BatchStudio]


@pytest.fixture
def build(tmp_path: Path) -> Iterator[Build]:
    """Create studios, and stop all of them in the end."""
    built: list[BatchStudio] = []

    def create(
        vision: FakeVision | None = None, ffmpeg: FakeAnalysisFFmpeg | None = None, **options: Any
    ) -> BatchStudio:
        gemini = MatchGemini(
            vision or two_steals(), ffmpeg or FakeAnalysisFFmpeg(), white=7, blue=5
        )
        built.append(BatchStudio(tmp_path / "projects", gemini, **options))
        return built[-1]

    yield create
    for studio in built:
        studio.manager.shutdown()


@pytest.fixture
def studio(build: Build) -> BatchStudio:
    return build()


@pytest.fixture
def restart() -> Iterator[Callable[..., BatchStudio]]:
    """Return the next process of a studio, and stop it in the end."""
    built: list[BatchStudio] = []

    def create(studio: BatchStudio, **options: Any) -> BatchStudio:
        studio.manager.shutdown()
        built.append(studio.restarted(**options))
        return built[-1]

    yield create
    for item in built:
        item.manager.shutdown()


Restart = Callable[..., BatchStudio]


def _caps(draft: StudioAnalysisDraft) -> list[tuple[str, int | None]]:
    return [(str(event.team_side), event.resolved_cap_number) for event in draft.events]


@contextmanager
def _locked_batch_state() -> Iterator[None]:
    """Let nobody read a batch state, like a virus scanner that has the file open."""
    read_bytes = Path.read_bytes

    def fail(path: Path) -> bytes:
        if path.name == BATCH_STATE_FILENAME:
            raise PermissionError(13, "Permission denied")
        return read_bytes(path)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "read_bytes", fail)
        yield


def _answered(gemini: MatchGemini) -> int:
    return sum(len(job.requests) for job in gemini.jobs.values())


# --------------------------------------------------------------------- a whole analysis


def test_all_requests_of_an_analysis_are_batch_jobs_for_half_the_price(
    studio: BatchStudio,
) -> None:
    project_id = studio.add_project()

    draft = studio.analyze(project_id, execution_mode="batch")

    gemini = studio.gemini
    assert gemini.stages == ["chunk", "sheet"]
    assert _caps(draft) == [("home", 7), ("guest", 5)]
    settings = studio.settings
    assert [job.model for job in gemini.jobs.values()] == [
        settings.gemini_pass1_model,
        settings.gemini_pass2_model,
    ]
    usage = draft.diagnostics.gemini_usage
    assert usage is not None
    for stage, job in zip((usage.pass1, usage.pass2), gemini.jobs.values(), strict=True):
        rates = settings.resolved_gemini_model_pricing[job.model]
        tokens = (PROMPT_TOKENS, ANSWER_TOKENS)
        full_price = sum(
            count * rate / 1e6 for count, rate in zip(tokens, rates.values(), strict=True)
        ) * len(job.requests)
        assert stage.usage.call_count == len(job.requests)
        assert stage.estimated_cost is not None
        assert stage.estimated_cost.total_cost_usd == pytest.approx(full_price / 2, abs=2e-6)
        assert stage.estimated_cost.pricing_tier == "batch"
    assert usage.estimated_cost is not None
    assert usage.estimated_cost.pricing_tier == "batch"


def test_nothing_of_a_finished_batch_analysis_is_left(studio: BatchStudio) -> None:
    project_id = studio.add_project()

    studio.analyze(project_id, execution_mode="batch")

    state = studio.analysis_state(project_id)
    assert state.execution_mode == "batch"
    assert (state.batch_job_name, state.batch_job_state, state.batch_stage) == (None, None, None)
    assert state.batch_submitted_at is not None
    assert state.batch_last_polled_at is not None
    assert not studio.state_file(project_id).exists()
    assert not (studio.store.project_dir(project_id) / PASS1_CACHE_DIRNAME).exists()
    assert studio.gemini.open_uploads == set()
    assert studio.gemini.cancelled == []


def test_the_model_watches_the_chunks_at_their_own_rate(studio: BatchStudio) -> None:
    project_id = studio.add_project()

    studio.analyze(project_id, execution_mode="batch")

    chunks = next(iter(studio.gemini.jobs.values())).requests
    assert len(chunks) == len(studio.gemini.ffmpeg.chunks)
    for request, chunk in zip(chunks, studio.gemini.ffmpeg.chunks, strict=True):
        contents: Any = request.contents
        assert contents[0].video_metadata.fps == chunk.fps


def test_the_project_tells_what_the_analysis_waits_for(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    studio.gemini.held = {"chunk"}

    studio.start(project_id)
    studio.wait_until_held("chunk")

    stored = json.loads(studio.state_file(project_id).read_text(encoding="utf-8"))
    (job,) = stored["jobs"]
    assert job["batchJobName"] == "batches/0"
    assert job["stage"] == "pass1"
    assert set(job["uploadedFileNames"]) == set(studio.gemini.uploads)
    assert len(job["itemKeys"]) == len(studio.gemini.uploads)
    assert stored["request"]["executionMode"] == "batch"
    assert GEMINI_KEY not in json.dumps(stored)
    studio.manager.shutdown()
    state = studio.analysis_state(project_id)
    assert (state.batch_job_name, state.batch_stage) == ("batches/0", "pass1")
    assert state.batch_job_state in {"JOB_STATE_PENDING", "JOB_STATE_RUNNING"}


def test_a_batch_needs_the_api_key(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    studio.manager._batches._client = GeminiBatchClient("")  # noqa: SLF001

    with pytest.raises(StudioAnalysisUnavailableError, match="batch jobs are unavailable"):
        studio.start(project_id)

    assert studio.analysis_state(project_id).status == "not_started"


# --------------------------------------------------------------------- restarts


@pytest.mark.parametrize("stage", ["chunk", "sheet"])
def test_a_restarted_service_goes_on_with_the_same_jobs(
    studio: BatchStudio, restart: Restart, stage: str
) -> None:
    project_id = studio.add_project()
    gemini = studio.gemini
    gemini.held = {stage}
    studio.start(project_id)
    studio.wait_until_held(stage)
    started_at = studio.analysis_state(project_id).started_at

    restarted = restart(studio)

    state = restarted.analysis_state(project_id)
    assert state.is_active, "a waiting analysis has not failed"
    assert gemini.cancelled == []
    gemini.held = set()
    assert restarted.manager.resume_pending_batches() == [project_id]
    project = restarted.wait(project_id)
    assert project.analysis_state.status == "completed", project.analysis_state
    assert project.analysis_state.started_at == started_at
    assert _caps(restarted.analyses.draft(project_id)) == [("home", 7), ("guest", 5)]
    assert gemini.stages == ["chunk", "sheet"], "no job was paid for twice"
    assert gemini.open_uploads == set()
    assert not restarted.state_file(project_id).exists()


def test_the_services_resume_at_their_start(
    studio: BatchStudio, restart: Restart, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = studio.add_project()
    studio.gemini.held = {"chunk"}
    studio.start(project_id)
    studio.wait_until_held("chunk")
    restarted = restart(studio)
    monkeypatch.setattr(
        services,
        "build_analysis_manager",
        lambda _settings, _ffmpeg, analyses: restarted.build_manager(analyses),
    )
    studio.gemini.held = set()
    ffmpeg: Any = studio.gemini.ffmpeg

    built = services.build_studio_services(restarted.settings, ffmpeg)

    try:
        restarted.manager = built.analysis_manager
        assert restarted.wait(project_id).analysis_state.status == "completed"
    finally:
        built.analysis_manager.shutdown()


def test_a_killed_process_leaves_an_analysis_that_can_go_on(
    studio: BatchStudio, restart: Restart
) -> None:
    project_id = studio.add_project()
    studio.gemini.held = {"chunk"}
    studio.start(project_id)
    studio.wait_until_held("chunk")
    studio.manager.shutdown()
    # Without a shutdown, the process would still have said "processing".
    studio.store.update(project_id, lambda project: project.with_analysis(status="processing"))
    work_dir = studio.store.project_dir(project_id) / "_analysis_tmp"
    work_dir.mkdir()
    (work_dir / "mezzanine.mp4").write_bytes(b"video")

    restarted = restart(studio)

    assert restarted.analysis_state(project_id).status == "processing"
    assert restarted.state_file(project_id).exists()
    assert not work_dir.exists()


@pytest.mark.parametrize("content", [None, "{damaged", '{"schemaVersion": "9.9"}'])
def test_an_analysis_without_known_jobs_has_failed(
    studio: BatchStudio, content: str | None
) -> None:
    project_id = studio.add_project()
    studio.store.update(
        project_id,
        lambda project: project.with_analysis(status="processing", execution_mode="batch"),
    )
    if content is not None:
        studio.state_file(project_id).write_text(content, encoding="utf-8")

    store = StudioProjectStore(studio.root)

    state = store.get(project_id).analysis_state
    assert (state.status, state.error_message) == ("failed", INTERRUPTED_ANALYSIS_MESSAGE)
    assert store.waiting_for_batch() == []


def test_an_analysis_that_cannot_go_on_keeps_its_jobs(
    studio: BatchStudio, restart: Restart
) -> None:
    project_id = studio.add_project()
    gemini = studio.gemini
    gemini.held = {"chunk"}
    studio.start(project_id)
    studio.wait_until_held("chunk")
    restarted = restart(studio)
    client = restarted.manager._batches._client  # noqa: SLF001
    restarted.manager._batches._client = GeminiBatchClient("")  # noqa: SLF001

    assert restarted.manager.resume_pending_batches() == []

    state = restarted.analysis_state(project_id)
    assert state.status == "failed"
    assert "GEMINI_API_KEY" in str(state.error_message)
    # With the key again, a new analysis takes over the old job.
    restarted.manager._batches._client = client  # noqa: SLF001
    gemini.held = set()
    restarted.analyze(project_id, execution_mode="batch")
    assert gemini.stages == ["chunk", "sheet"]


def test_a_missing_review_video_ends_a_resumed_analysis(
    studio: BatchStudio, restart: Restart
) -> None:
    project_id = studio.add_project()
    studio.gemini.held = {"chunk"}
    studio.start(project_id)
    studio.wait_until_held("chunk")
    restarted = restart(studio)
    (studio.store.project_dir(project_id) / REVIEW_VIDEO_FILENAME).unlink()

    assert restarted.manager.resume_pending_batches() == []

    assert restarted.analysis_state(project_id).status == "failed"


def _two_waiting(studio: BatchStudio, restart: Restart) -> tuple[BatchStudio, list[UUID]]:
    """Return the next process of a studio in which two analyses wait for a job of their own."""
    studio.gemini.held = {"chunk"}
    for count in (1, 2):
        studio.start(studio.add_project())
        studio.wait_until_held("chunk", count)
        studio = restart(studio)
    return studio, studio.store.waiting_for_batch()


def test_a_project_that_cannot_be_written_does_not_stop_the_others(
    studio: BatchStudio, restart: Restart, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio, (locked, other) = _two_waiting(studio, restart)
    gemini, update = studio.gemini, studio.store.update
    gemini.held = set()
    jobs = studio.state_file(locked).read_bytes()

    def fail_for_locked(project_id: UUID, change: Any) -> Any:
        if project_id == locked:
            raise StudioProjectStorageError("the drive is read-only")
        return update(project_id, change)

    with monkeypatch.context() as patch:
        patch.setattr(studio.store, "update", fail_for_locked)
        assert studio.manager.resume_pending_batches() == [other]
        assert studio.wait(other).analysis_state.status == "completed"

    assert studio.state_file(locked).read_bytes() == jobs
    assert gemini.cancelled == []
    studio = restart(studio)
    assert studio.manager.resume_pending_batches() == [locked]
    assert studio.wait(locked).analysis_state.status == "completed"
    assert gemini.stages.count("chunk") == 2, "no job was paid for twice"


def test_an_analysis_goes_on_only_if_its_jobs_can_be_read(
    studio: BatchStudio, restart: Restart
) -> None:
    project_id = studio.add_project()
    gemini = studio.gemini
    gemini.held = {"chunk"}
    studio.start(project_id)
    studio.wait_until_held("chunk")

    with _locked_batch_state():
        restarted = restart(studio)
        assert restarted.analysis_state(project_id).is_active, "there may be jobs to wait for"
        assert restarted.manager.resume_pending_batches() == []

    state = restarted.analysis_state(project_id)
    assert state.status == "failed"
    assert "cannot be read: Permission denied" in str(state.error_message)
    assert gemini.cancelled == []
    gemini.held = set()
    restarted.analyze(project_id, execution_mode="batch")
    assert gemini.stages == ["chunk", "sheet"], "the old job was still known"


def test_changed_options_survive_a_restart_without_a_new_job(
    studio: BatchStudio, restart: Restart
) -> None:
    project_id = studio.add_project()
    gemini = studio.gemini
    _fail_to_watch(studio, project_id)
    _watch_again(studio, project_id, WITHOUT_PASS2)

    state = studio.store.batch_state(project_id)
    assert state is not None
    assert (state.request.skip_pass2, studio.known_jobs(project_id)) == (True, ["batches/0"])
    restarted = restart(studio)
    gemini.held = set()
    assert restarted.manager.resume_pending_batches() == [project_id]

    assert restarted.wait(project_id).analysis_state.status == "completed"
    assert gemini.stages == ["chunk"], "nobody wants the caps any more"


# --------------------------------------------------------------------- a new analysis


def _fail_to_watch(studio: BatchStudio, project_id: UUID) -> None:
    """Let an analysis fail although its job is still running at Google."""
    studio.gemini.held = {"chunk"}
    studio.gemini.poll_errors = [errors.APIError(403, {"error": {"message": "no access"}})]
    studio.start(project_id)
    state = studio.wait(project_id).analysis_state
    assert state.status == "failed"
    assert state.batch_job_name == "batches/0"
    studio.gemini.held = set()


def _watch_again(
    studio: BatchStudio, project_id: UUID, request: StudioAnalyzeRequest = BATCH
) -> None:
    """Start an analysis that waits for the job that :func:`_fail_to_watch` has left."""
    studio.gemini.held = {"chunk"}
    studio.gemini.jobs["batches/0"].polls = 0
    studio.start(project_id, request)
    studio.wait_until_held("chunk")


def test_unknown_jobs_are_not_paid_for_again(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    _fail_to_watch(studio, project_id)
    jobs = studio.state_file(project_id).read_bytes()

    with _locked_batch_state():
        with pytest.raises(StudioProjectStorageError, match="may still be running"):
            studio.store.batch_state(project_id)
        studio.start(project_id)
        state = studio.wait(project_id).analysis_state

    assert state.status == "failed"
    assert "cannot be read: Permission denied" in str(state.error_message)
    assert studio.gemini.stages == ["chunk"], "nothing was submitted again"
    assert studio.state_file(project_id).read_bytes() == jobs
    studio.analyze(project_id, execution_mode="batch")
    assert studio.gemini.stages == ["chunk", "sheet"]


def test_a_new_analysis_takes_over_the_job_of_a_failed_one(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    _fail_to_watch(studio, project_id)

    studio.analyze(project_id, execution_mode="batch")

    assert studio.gemini.stages == ["chunk", "sheet"]
    assert studio.gemini.cancelled == []


def test_jobs_about_another_video_are_cancelled(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    _fail_to_watch(studio, project_id)
    old_uploads = set(studio.gemini.uploads)
    video = studio.store.project_dir(project_id) / REVIEW_VIDEO_FILENAME
    video.write_bytes(b"another review video")

    studio.analyze(project_id, execution_mode="batch")

    assert studio.gemini.cancelled == ["batches/0"]
    assert studio.gemini.stages == ["chunk", "chunk", "sheet"]
    assert old_uploads <= set(studio.gemini.deleted)


def test_a_useless_job_that_is_not_cancelled_stays_known(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    _fail_to_watch(studio, project_id)
    old_uploads = set(studio.gemini.uploads)
    video = studio.store.project_dir(project_id) / REVIEW_VIDEO_FILENAME
    video.write_bytes(b"another review video")
    # Once when the new analysis starts, and once more when it has ended.
    studio.gemini.cancel_errors = [TimeoutError("timed out"), TimeoutError("timed out")]

    draft = studio.analyze(project_id, execution_mode="batch")

    assert _caps(draft) == [("home", 7), ("guest", 5)]
    assert studio.known_jobs(project_id) == ["batches/0"]
    assert studio.gemini.open_uploads == old_uploads, "the job may still need its videos"
    studio.manager.cancel(project_id)
    assert studio.gemini.cancelled == ["batches/0"]
    assert studio.gemini.open_uploads == set()
    assert not studio.state_file(project_id).exists()


def test_an_interactive_analysis_gives_up_the_old_jobs(studio: BatchStudio, tmp_path: Path) -> None:
    project_id = studio.add_project()
    _fail_to_watch(studio, project_id)
    interactive = FakeStudio(
        tmp_path / "projects", ffmpeg=studio.gemini.ffmpeg, batch_client=studio.batch_client
    )

    try:
        draft = interactive.analyze(project_id)
    finally:
        interactive.manager.shutdown()

    assert studio.gemini.cancelled == ["batches/0"]
    assert studio.gemini.open_uploads == set()
    assert not studio.state_file(project_id).exists()
    assert draft.diagnostics.gemini_usage is not None
    cost = draft.diagnostics.gemini_usage.estimated_cost
    assert cost is not None
    assert cost.pricing_tier == "standard"
    state = studio.analysis_state(project_id)
    assert (state.execution_mode, state.batch_submitted_at) == ("interactive", None)


# --------------------------------------------------------------------- cancellation


@pytest.mark.parametrize("stage", ["chunk", "sheet"])
def test_a_cancelled_analysis_cancels_its_job(studio: BatchStudio, stage: str) -> None:
    project_id = studio.add_project()
    gemini = studio.gemini
    gemini.held = {stage}
    studio.start(project_id)
    studio.wait_until_held(stage)

    studio.manager.cancel(project_id)

    (job,) = [job for job in gemini.jobs.values() if job.stage == stage]
    assert gemini.cancelled == [job.name], "the finished job is not touched"
    assert gemini.open_uploads == set()
    assert not studio.state_file(project_id).exists()
    state = studio.analysis_state(project_id)
    assert state.status == "cancelled"
    assert (state.batch_job_name, state.batch_job_state, state.batch_stage) == (None, None, None)


def test_a_resumed_analysis_can_be_cancelled_in_the_queue(
    studio: BatchStudio, restart: Restart
) -> None:
    first, second = studio.add_project(), studio.add_project()
    gemini = studio.gemini
    gemini.held = {"chunk"}
    for count, project_id in enumerate((first, second), start=1):
        # One after the other, so both have a job of their own.
        studio.start(project_id)
        studio.wait_until_held("chunk", count)
        studio = restart(studio)
    resumed = studio.manager.resume_pending_batches()
    assert set(resumed) == {first, second}

    studio.manager.cancel(resumed[1])

    assert studio.analysis_state(resumed[1]).status == "cancelled"
    assert studio.analysis_state(resumed[1]).batch_job_name is None
    assert not studio.state_file(resumed[1]).exists()
    assert len(gemini.cancelled) == 1
    gemini.held = set()
    assert studio.wait(resumed[0]).analysis_state.status == "completed"


def test_the_job_of_a_failed_analysis_can_be_cancelled(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    _fail_to_watch(studio, project_id)

    studio.manager.cancel(project_id)

    assert studio.gemini.cancelled == ["batches/0"]
    assert studio.gemini.open_uploads == set()
    assert not studio.state_file(project_id).exists()
    state = studio.analysis_state(project_id)
    assert (state.status, state.batch_job_name) == ("failed", None)


def test_a_job_is_known_until_its_cancellation_is_confirmed(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    gemini = studio.gemini
    _fail_to_watch(studio, project_id)
    uploads = set(gemini.uploads)
    gemini.cancel_errors = [TimeoutError("timed out")]

    studio.manager.cancel(project_id)

    assert gemini.cancelled == []
    assert studio.known_jobs(project_id) == ["batches/0"]
    assert gemini.open_uploads == uploads, "the job may still need its videos"

    studio.manager.cancel(project_id)

    assert gemini.cancelled == ["batches/0"]
    assert gemini.open_uploads == set()
    assert not studio.state_file(project_id).exists()


def test_a_new_analysis_does_not_wait_for_a_job_that_was_given_up(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    _fail_to_watch(studio, project_id)
    studio.gemini.cancel_errors = [TimeoutError("Google may have cancelled it all the same")]
    studio.manager.cancel(project_id)

    draft = studio.analyze(project_id, execution_mode="batch")

    assert _caps(draft) == [("home", 7), ("guest", 5)]
    assert studio.gemini.cancelled == ["batches/0"]
    assert studio.gemini.stages == ["chunk", "chunk", "sheet"]


def test_a_cancellation_keeps_a_job_that_was_added_meanwhile(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    gemini = studio.gemini
    _fail_to_watch(studio, project_id)

    def cancel_slowly(*, name: str) -> None:
        state = studio.store.batch_state(project_id)
        assert state is not None
        newer = state.jobs[0].model_copy(update={"batch_job_name": "batches/newer"})
        studio.store.save_batch_state(project_id, state.with_job(newer))
        gemini.cancelled.append(name)

    gemini.batches.cancel = cancel_slowly

    studio.manager.cancel(project_id)

    assert gemini.cancelled == ["batches/0"]
    assert studio.known_jobs(project_id) == ["batches/newer"]


def test_a_cancellation_spares_the_job_that_a_newer_analysis_waits_for(
    studio: BatchStudio, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = studio.add_project()
    _fail_to_watch(studio, project_id)
    cancel = StudioJobManager.cancel

    def start_meanwhile(manager: StudioJobManager, cancelled_id: UUID) -> None:
        cancel(manager, cancelled_id)
        _watch_again(studio, project_id)

    monkeypatch.setattr(StudioJobManager, "cancel", start_meanwhile)

    studio.manager.cancel(project_id)

    assert studio.gemini.cancelled == []
    assert studio.known_jobs(project_id) == ["batches/0"]
    assert studio.analysis_state(project_id).batch_job_name == "batches/0"
    studio.gemini.held = set()
    assert studio.wait(project_id).analysis_state.status == "completed"
    assert studio.gemini.stages == ["chunk", "sheet"]


def test_a_new_analysis_waits_until_the_old_jobs_are_cancelled(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    gemini = studio.gemini
    _fail_to_watch(studio, project_id)
    is_cancelling, may_go_on = threading.Event(), threading.Event()

    def cancel_slowly(*, name: str) -> None:
        is_cancelling.set()
        assert may_go_on.wait(WAIT_SEC)
        gemini.cancelled.append(name)

    gemini.batches.cancel = cancel_slowly
    cancellation = threading.Thread(target=studio.manager.cancel, args=(project_id,))
    cancellation.start()
    assert is_cancelling.wait(WAIT_SEC)
    gemini.polled.clear()

    studio.start(project_id)
    has_taken_over = gemini.polled.wait(0.5)
    may_go_on.set()
    cancellation.join(WAIT_SEC)

    assert not has_taken_over, "nobody waits for a job that is being cancelled"
    assert studio.wait(project_id).analysis_state.status == "completed"
    assert gemini.stages == ["chunk", "chunk", "sheet"]
    assert gemini.cancelled == ["batches/0"]


def test_jobs_that_cannot_be_read_are_not_forgotten(
    studio: BatchStudio, caplog: pytest.LogCaptureFixture
) -> None:
    project_id = studio.add_project()
    _fail_to_watch(studio, project_id)

    with _locked_batch_state():
        studio.manager.cancel(project_id)

    assert "Batch jobs of Studio project" in caplog.text
    assert studio.known_jobs(project_id) == ["batches/0"]


def test_another_process_keeps_its_batch(studio: BatchStudio, restart: Restart) -> None:
    project_id = studio.add_project()
    studio.gemini.held = {"chunk"}
    studio.start(project_id)
    studio.wait_until_held("chunk")
    restarted = restart(studio)

    with pytest.raises(StudioProjectBusyError, match="Another process"):
        restarted.manager.cancel(project_id)

    assert studio.gemini.cancelled == []
    assert studio.state_file(project_id).exists()


# --------------------------------------------------------------------- Pass 1


def test_the_good_answers_of_a_partly_failed_batch_are_kept(build: Build) -> None:
    studio = build()
    project_id = studio.add_project()
    gemini = studio.gemini
    bad: dict[str, Reply] = {"chunk-0001": REFUSED, "chunk-0002": "{cut off", "chunk-0003": None}
    gemini.scripted = lambda key: bad.get(key[:10], False)
    gemini.end_state = types.JobState.JOB_STATE_PARTIALLY_SUCCEEDED

    studio.start(project_id)
    state = studio.wait(project_id).analysis_state

    count = len(gemini.ffmpeg.chunks)
    assert count > len(bad)
    assert state.status == "failed"
    assert f"3 of {count} chunks got no usable answer" in str(state.error_message)
    assert gemini.stages == ["chunk"], "nothing else was asked, and nothing at the full price"
    assert gemini.open_uploads == set()
    cache = studio.store.project_dir(project_id) / PASS1_CACHE_DIRNAME
    assert len(list(cache.iterdir())) == count - 3

    gemini.scripted = lambda _: False
    draft = studio.analyze(project_id, execution_mode="batch")

    first, second = [job for job in gemini.jobs.values() if job.stage == "chunk"]
    assert [key_of(item)[:10] for item in second.requests] == sorted(bad)
    assert len(first.requests) == count
    assert _caps(draft) == [("home", 7), ("guest", 5)]


def test_a_job_that_google_has_forgotten_is_forgotten_here_too(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    studio.gemini.held = {"chunk"}
    studio.gemini.poll_errors = [errors.APIError(404, {"error": {"message": "not found"}})]

    studio.start(project_id)
    state = studio.wait(project_id).analysis_state

    assert state.status == "failed"
    assert "does not know the batch job" in str(state.error_message)
    assert studio.gemini.open_uploads == set()
    studio.gemini.held = set()
    studio.analyze(project_id, execution_mode="batch")
    assert studio.gemini.stages == ["chunk", "chunk", "sheet"], "the old one has no answers"


def test_only_gemini_can_answer_a_batch(studio: BatchStudio, tmp_path: Path) -> None:
    other = FakeStudio(tmp_path / "other", batch_client=studio.batch_client)
    project_id = other.add_project()

    try:
        other.manager.start(project_id, BATCH)
        state = other.wait(project_id).analysis_state
    finally:
        other.manager.shutdown()

    assert (state.status, studio.gemini.jobs) == ("failed", {})
    assert state.error_message == "The vision model cannot answer batch jobs."


@pytest.mark.parametrize("end_state", ["JOB_STATE_FAILED", "JOB_STATE_EXPIRED"])
def test_a_failed_pass_1_batch_ends_the_analysis(studio: BatchStudio, end_state: str) -> None:
    project_id = studio.add_project()
    studio.gemini.scripted = lambda _: None
    studio.gemini.end_state = types.JobState(end_state)

    studio.start(project_id)
    state = studio.wait(project_id).analysis_state

    assert state.status == "failed"
    assert end_state in str(state.error_message)
    assert studio.gemini.stages == ["chunk"]
    assert not studio.store.batch_state(project_id).jobs  # type: ignore[union-attr]


def test_a_refused_batch_ends_the_analysis(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    message = f"bad request with {GEMINI_KEY}"
    studio.gemini.create_errors = [errors.APIError(400, {"error": {"message": message}})]

    studio.start(project_id)
    state = studio.wait(project_id).analysis_state

    assert state.status == "failed"
    assert "batches.create failed" in str(state.error_message)
    assert GEMINI_KEY not in str(state.error_message)
    assert studio.gemini.jobs == {}
    assert studio.gemini.open_uploads == set()


def _fail_to_save(*_: Any) -> None:
    raise StudioProjectStorageError("disk full")


def test_a_job_that_can_neither_be_remembered_nor_cancelled_is_named(
    studio: BatchStudio, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    project_id = studio.add_project()
    monkeypatch.setattr(studio.store, "save_batch_state", _fail_to_save)
    studio.gemini.cancel_errors = [TimeoutError("timed out")]

    studio.start(project_id)
    state = studio.wait(project_id).analysis_state

    assert (state.status, state.error_message) == ("failed", "disk full")
    found = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.ERROR and "still running remotely" in record.getMessage()
    ]
    assert len(found) == 1
    assert "batches/0" in found[0]
    assert studio.gemini.open_uploads == set(studio.gemini.uploads)


def test_a_job_that_cannot_be_remembered_is_given_up(
    studio: BatchStudio, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = studio.add_project()
    monkeypatch.setattr(studio.store, "save_batch_state", _fail_to_save)

    studio.start(project_id)
    state = studio.wait(project_id).analysis_state

    assert (state.status, state.error_message) == ("failed", "disk full")
    assert studio.gemini.cancelled == ["batches/0"]
    assert studio.gemini.open_uploads == set()


def test_a_budget_that_is_too_small_is_noticed_before_the_batch(build: Build) -> None:
    studio = build(gemini_max_calls_per_job=2, gemini_max_calls_per_video_minute=0)
    project_id = studio.add_project()

    studio.start(project_id)
    state = studio.wait(project_id).analysis_state

    assert state.status == "failed"
    assert studio.gemini.jobs == {}
    assert studio.gemini.uploads == {}


# --------------------------------------------------------------------- the protocol refiner


def _with_overlooked_row(build: Build) -> tuple[BatchStudio, UUID, float]:
    """Return a match in which Pass 1 misses one exclusion, and when that one happened."""
    filmed = film(CLEAN_ROWS, lead_sec=6.0)
    vision = vision_of(filmed)
    missed = next(event for event in vision.events if event.action == "EXCLUSION")
    vision.events.remove(missed)
    studio = build(vision, MezzanineFFmpeg())
    clips: Any = studio.gemini.ffmpeg
    locator = GeminiRowLocator.from_settings(app_settings(), studio.gemini)
    studio.refiner = ProtocolRefiner(clips, locator, RefinementOptions())
    studio.manager.shutdown()
    studio.manager = studio.build_manager(studio.analyses)
    studio.gemini.row_time_sec = missed.time_sec
    project_id = studio.add_project(
        period_map(*recordings_of(filmed)), protocol=protocol_of(CLEAN_ROWS)
    )
    return studio, project_id, missed.time_sec


def test_overlooked_rows_are_searched_in_one_batch(build: Build) -> None:
    studio, project_id, truth = _with_overlooked_row(build)

    draft = studio.analyze(project_id, execution_mode="batch")

    assert "row" in studio.gemini.stages
    counts = draft.diagnostics
    assert (counts.protocol_refined_count, counts.protocol_interpolated_count) == (1, 0)
    assert any(
        event.source == "protocol" and event.video_time_sec == pytest.approx(truth)
        for event in draft.events
    )
    (job,) = [job for job in studio.gemini.jobs.values() if job.stage == "row"]
    contents: Any = job.requests[0].contents
    assert contents[0].video_metadata.fps == studio.gemini.ffmpeg.chunks[0].fps
    assert counts.gemini_usage is not None
    verifier = counts.gemini_usage.verifier
    assert verifier is not None
    assert verifier.estimated_cost is not None
    assert (verifier.usage.call_count, verifier.estimated_cost.pricing_tier) == (1, "batch")
    assert studio.gemini.open_uploads == set()
    assert not list(studio.store.project_dir(project_id).rglob("row*.mp4"))


@pytest.mark.parametrize("reply", [REFUSED, None, "{cut off"])
def test_a_failed_search_keeps_the_estimates(build: Build, reply: Reply) -> None:
    studio, project_id, _ = _with_overlooked_row(build)
    studio.gemini.scripted = lambda key: reply if key.startswith("row") else False

    draft = studio.analyze(project_id, execution_mode="batch")

    counts = draft.diagnostics
    assert (counts.protocol_refined_count, counts.protocol_interpolated_count) == (0, 1)
    assert any("The Gemini batch answered for 0 of 1" in text for text in counts.warnings)
    assert studio.gemini.stages.count("row") == 1


def test_a_clip_that_cannot_be_cut_is_not_searched(
    build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio, project_id, _ = _with_overlooked_row(build)

    def fail(**_: Any) -> Path:
        raise RuntimeError("damaged video")

    monkeypatch.setattr(studio.gemini.ffmpeg, "cut_verification_clip", fail)

    draft = studio.analyze(project_id, execution_mode="batch")

    assert draft.diagnostics.protocol_interpolated_count == 1
    assert any("damaged video" in text for text in draft.diagnostics.warnings)
    assert "row" not in studio.gemini.stages


def test_an_analysis_can_be_cancelled_during_the_search(build: Build) -> None:
    studio, project_id, _ = _with_overlooked_row(build)
    studio.gemini.held = {"row"}
    studio.start(project_id)
    studio.wait_until_held("row")

    studio.manager.cancel(project_id)

    assert studio.analysis_state(project_id).status == "cancelled"
    assert len(studio.gemini.cancelled) == 1
    assert studio.gemini.open_uploads == set()


# --------------------------------------------------------------------- Pass 2


def _sheet_jobs(gemini: MatchGemini) -> list[list[str]]:
    """Return the keys of every job with contact sheets."""
    jobs = [job for job in gemini.jobs.values() if job.stage == "sheet"]
    return [[key_of(request) for request in job.requests] for job in jobs]


def test_players_of_a_wrong_color_are_replaced_in_a_second_batch(build: Build) -> None:
    studio = build(detector=CrowdedDetector())
    project_id = studio.add_project()

    def first_sheet_is_blue(key: str) -> Reply | bool:
        is_first_round = len(_sheet_jobs(studio.gemini)) == 1
        if key.startswith("sheet-000100") and is_first_round:
            return gemini_reply(5, 0.95, "blue")
        return False

    studio.gemini.scripted = first_sheet_is_blue

    draft = studio.analyze(project_id, execution_mode="batch")

    first, second = _sheet_jobs(studio.gemini)
    assert len(first) == 2, "both teams are in one job"
    assert second == [key for key in first if key.startswith("sheet-000100")]
    steal = next(event for event in draft.events if event.team_side == "home")
    assert steal.has_retry_crop_sheet
    assert steal.candidate_lineup_ids[0].cap_number == 7
    assert draft.diagnostics.gemini_usage is not None
    pass2 = draft.diagnostics.gemini_usage.pass2
    assert pass2.usage.call_count == 3
    assert pass2.estimated_cost is not None
    assert pass2.estimated_cost.pricing_tier == "batch"
    sheets = [
        request.contents[0].inline_data.data  # type: ignore[index, union-attr]
        for job in studio.gemini.jobs.values()
        if job.stage == "sheet"
        for request in job.requests
    ]
    assert len(set(sheets)) == 3, "the second batch shows another player"


def test_answers_to_another_prompt_are_not_used(build: Build, restart: Restart) -> None:
    studio = build(pass2_cap_ocr_prompt_mode="default")
    project_id = studio.add_project()
    gemini = studio.gemini
    gemini.held = {"sheet"}
    studio.start(project_id)
    studio.wait_until_held("sheet")

    restarted = restart(studio, pass2_cap_ocr_prompt_mode="strict")
    gemini.held = set()
    restarted.manager.resume_pending_batches()

    assert restarted.wait(project_id).analysis_state.status == "completed"
    assert gemini.stages == ["chunk", "sheet", "sheet"]
    old, new = [job for job in gemini.jobs.values() if job.stage == "sheet"]
    assert gemini.cancelled == [old.name]
    assert {key_of(item) for item in old.requests}.isdisjoint(key_of(i) for i in new.requests)
    prompts: list[Any] = [job.requests[0].contents for job in (old, new)]
    assert ["STRICT" in contents[1] for contents in prompts] == [False, True]


def test_an_interactive_analysis_finds_the_same_players(build: Build, tmp_path: Path) -> None:
    studio = build()
    batch = studio.analyze(studio.add_project(), execution_mode="batch")
    interactive_studio = FakeStudio(tmp_path / "interactive")

    try:
        interactive = interactive_studio.analyze(interactive_studio.add_project())
    finally:
        interactive_studio.manager.shutdown()

    def found(draft: StudioAnalysisDraft) -> list[dict[str, Any]]:
        return [
            event.model_dump(exclude={"id", "mirrored_event_id", "leads_to_event_id"})
            for event in draft.events
        ]

    assert found(batch) == found(interactive)


def test_no_sheet_is_read_at_the_full_price_if_its_batch_fails(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    studio.gemini.scripted = lambda key: REFUSED if key.startswith("sheet") else False

    draft = studio.analyze(project_id, execution_mode="batch")

    assert _caps(draft) == [("home", None), ("guest", None)]
    assert all(event.has_crop_sheet and event.needs_review for event in draft.events)
    assert any("2 cap sheets were not read" in text for text in draft.diagnostics.warnings)


def test_the_local_ocr_reads_what_the_batch_did_not(build: Build) -> None:
    fallback = FakeCapResolver(white=7, blue=5)
    studio = build(fallback=fallback)
    project_id = studio.add_project()
    studio.gemini.scripted = lambda key: None if key.startswith("sheet") else False

    draft = studio.analyze(project_id, execution_mode="batch")

    assert _caps(draft) == [("home", 7), ("guest", 5)]
    assert len(fallback.calls) == 2
    assert all(call["crops"] for call in fallback.calls), "it needs the decoded pictures"


def test_one_failed_job_does_not_cost_the_answers_of_the_others(
    build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio = build()
    project_id = studio.add_project()
    monkeypatch.setattr(
        batch_session, "partition_requests", partial(partition_requests, max_bytes=1)
    )
    lost = "sheet-000100"
    studio.gemini.scripted = lambda key: None if key.startswith(lost) else False

    draft = studio.analyze(project_id, execution_mode="batch")

    assert [len(keys) for keys in _sheet_jobs(studio.gemini)] == [1, 1]
    assert _caps(draft) == [("home", None), ("guest", 5)]


def test_an_unreadable_answer_only_affects_its_own_event(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    studio.gemini.scripted = lambda key: "{cut" if key.startswith("sheet-000100") else False

    draft = studio.analyze(project_id, execution_mode="batch")

    assert _caps(draft) == [("home", None), ("guest", 5)]
    assert draft.diagnostics.gemini_usage is not None
    assert draft.diagnostics.gemini_usage.pass2.usage.call_count == 2, "both were paid for"


def test_the_caps_are_not_read_beyond_the_budget(build: Build) -> None:
    options = AnalysisOptions()
    chunks = FFmpegClient.compute_chunk_windows(
        600.0, options.pass1_chunk_duration_sec, options.pass1_overlap_sec
    )
    # One call is left, but both teams need one.
    studio = build(gemini_max_calls_per_job=len(chunks) + 1, gemini_max_calls_per_video_minute=0)
    project_id = studio.add_project()

    draft = studio.analyze(project_id, execution_mode="batch")

    assert studio.gemini.stages == ["chunk"]
    assert _caps(draft) == [("home", None), ("guest", None)]


def test_a_refused_cap_batch_leaves_the_events_open(
    studio: BatchStudio, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = studio.add_project()
    create = studio.gemini.batches.create

    def refuse_sheets(*, src: list[types.InlinedRequest], **options: Any) -> types.BatchJob:
        if key_of(src[0]).startswith("sheet"):
            raise errors.APIError(400, {"error": {"message": "too large"}})
        return create(src=src, **options)

    monkeypatch.setattr(studio.gemini.batches, "create", refuse_sheets)

    draft = studio.analyze(project_id, execution_mode="batch")

    assert _caps(draft) == [("home", None), ("guest", None)]
    assert any("too large" in text for text in draft.diagnostics.warnings)


# --------------------------------------------------------------------- the state file


def test_equal_requests_keep_apart() -> None:
    assert unique_keys(["a", "b", "a", "a"]) == ["a", "b", "a-2", "a-3"]


def test_the_state_file_belongs_to_the_service(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    state = StudioBatchState(request=BATCH)

    studio.store.save_batch_state(project_id, state)
    assert studio.store.batch_state(project_id) == state
    assert not studio.store.is_waiting_for_batch(project_id)
    studio.store.drop_batch_state(project_id)
    studio.store.drop_batch_state(project_id)

    assert studio.store.batch_state(project_id) is None


def test_an_analysis_cannot_go_on_with_jobs_that_were_given_up(studio: BatchStudio) -> None:
    project_id = studio.add_project()
    _fail_to_watch(studio, project_id)
    studio.store.update(project_id, lambda project: project.with_analysis(status="processing"))
    assert studio.store.is_waiting_for_batch(project_id)
    state = studio.store.batch_state(project_id)
    assert state is not None

    given_up = [job.model_copy(update={"is_given_up": True}) for job in state.jobs]
    studio.store.save_batch_state(project_id, state.model_copy(update={"jobs": given_up}))

    assert not studio.store.is_waiting_for_batch(project_id)


def test_the_batch_state_is_only_informative(
    studio: BatchStudio, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = studio.add_project()
    update = studio.store.update

    def fail_for_batches(project_id: UUID, change: Any) -> Any:
        before = studio.store.get(project_id)
        changed = change(before).analysis_state
        if changed.batch_job_state != before.analysis_state.batch_job_state and changed.is_active:
            raise StudioProjectStorageError("locked by a virus scanner")
        return update(project_id, change)

    monkeypatch.setattr(studio.store, "update", fail_for_batches)

    draft = studio.analyze(project_id, execution_mode="batch")

    assert _caps(draft) == [("home", 7), ("guest", 5)]


def test_leftovers_that_cannot_be_read_are_only_logged(
    studio: BatchStudio, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    project_id = studio.add_project()

    def fail(*_: Any) -> None:
        raise StudioProjectStorageError("a link")

    monkeypatch.setattr(studio.store, "batch_state", fail)

    studio.manager.cancel(project_id)

    assert "Batch jobs of Studio project" in caplog.text


def test_old_projects_have_no_batch_fields() -> None:
    state = StudioAnalysisState.model_validate({"status": "completed", "hasDraft": True})

    assert state.execution_mode is None
    assert not state.is_active_batch
    assert SimpleNamespace(**state.model_dump()).batch_job_name is None


# --------------------------------------------------------------------- CLI and HTTP API


@pytest.fixture
def analyze_command(
    studio: BatchStudio, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., int]:
    """Run ``studio-analyze`` on the projects of the studio."""
    monkeypatch.setattr(
        cli_studio_analysis,
        "build_analysis_manager",
        lambda _settings, _ffmpeg, analyses: studio.build_manager(analyses),
    )
    monkeypatch.setattr(cli_studio, "_POLL_INTERVAL_SEC", POLL_SEC)
    (tmp_path / "test.env").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    def run(project_id: UUID, *args: str) -> int:
        options = ["--projects-dir", "projects", "--env-file", "test.env"]
        return cli_main(["studio-analyze", "--project-id", str(project_id), *options, *args])

    return run


def test_the_command_analyses_in_batch_mode(
    studio: BatchStudio, analyze_command: Callable[..., int]
) -> None:
    project_id = studio.add_project()

    assert analyze_command(project_id, "--execution-mode", "batch") == 0

    assert studio.gemini.stages == ["chunk", "sheet"]
    assert studio.analysis_state(project_id).execution_mode == "batch"


def test_the_command_goes_on_with_the_jobs_of_a_stopped_process(
    studio: BatchStudio, analyze_command: Callable[..., int]
) -> None:
    project_id = studio.add_project()
    studio.gemini.held = {"chunk"}
    studio.start(project_id)
    studio.wait_until_held("chunk")
    studio.manager.shutdown()
    assert studio.analysis_state(project_id).is_active
    studio.gemini.held = set()

    assert analyze_command(project_id, "--execution-mode", "batch") == 0

    assert studio.gemini.stages == ["chunk", "sheet"]
    assert studio.gemini.cancelled == []


def test_the_command_knows_two_modes(
    studio: BatchStudio, analyze_command: Callable[..., int], capsys: pytest.CaptureFixture[str]
) -> None:
    project_id = studio.add_project()

    with pytest.raises(SystemExit):
        analyze_command(project_id, "--execution-mode", "cheap")

    assert "interactive" in capsys.readouterr().err
    assert studio.gemini.jobs == {}


@pytest.fixture
def client(studio: BatchStudio, tmp_path: Path) -> Iterator[TestClient]:
    app = create_app(
        settings=studio.settings,
        orchestrator=_build_mock_orchestrator(work_dir=tmp_path),
        protocol_parser=FakeProtocolParser(),
        studio_services=studio.services(),
    )
    with TestClient(app, headers={INTERNAL_API_KEY_HEADER: "secret-test-key"}) as client:
        yield client


def test_a_batch_analysis_is_started_watched_and_cancelled_over_http(
    client: TestClient, studio: BatchStudio
) -> None:
    project_id = studio.add_project()
    url = f"/v1/studio/projects/{project_id}"
    studio.gemini.held = {"chunk"}

    queued = client.post(f"{url}/analyze", json={"executionMode": "batch"})
    studio.wait_until_held("chunk")
    waiting = client.get(url).json()["analysisState"]
    again = client.post(f"{url}/analyze", json={"executionMode": "batch"})
    cancelled = client.delete(f"{url}/analyze")

    assert queued.status_code == 202
    assert queued.json()["analysisState"]["executionMode"] == "batch"
    assert (waiting["batchJobName"], waiting["batchStage"]) == ("batches/0", "pass1")
    assert waiting["batchJobState"] in {"JOB_STATE_PENDING", "JOB_STATE_RUNNING"}
    assert waiting["batchSubmittedAt"] is not None
    assert waiting["batchLastPolledAt"] is not None
    assert again.status_code == 409
    assert cancelled.status_code in {200, 204}
    state = client.get(url).json()["analysisState"]
    assert (state["status"], state["batchJobName"]) == ("cancelled", None)
    assert studio.gemini.cancelled == ["batches/0"]


def test_an_unknown_mode_is_refused_over_http(client: TestClient, studio: BatchStudio) -> None:
    url = f"/v1/studio/projects/{studio.add_project()}/analyze"

    assert client.post(url, json={"executionMode": "cheap"}).status_code == 422
