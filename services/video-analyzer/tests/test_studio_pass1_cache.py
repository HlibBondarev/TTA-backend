"""Pass 1 answers that survive an analysis which did not finish (#285)."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from tests.protocol_support import studio_payload
from tests.studio_analysis_support import (
    PERIOD_START,
    FakeVision,
    heard,
    open_play_vision,
    period_map,
    seen,
)
from tests.studio_support import link_folder, make_clip, video_probe
from tests.studio_workspace import FakeStudio, VisionGate
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.studio.analysis_store import StudioAnalysisStore
from video_analyzer.studio.draft_models import StudioAnalysisDraft, StudioAnalyzeRequest
from video_analyzer.studio.dual_vision import GeminiDualPass1Analyzer, PhysicalChunkResult
from video_analyzer.studio.errors import StudioProjectBusyError, StudioProjectStorageError
from video_analyzer.studio.pass1_cache import Pass1Cache, run_fingerprint
from video_analyzer.studio.pass2_dual import DualPass2
from video_analyzer.studio.project_files import (
    PASS1_CACHE_DIRNAME,
    REVIEW_VIDEO_FILENAME,
    cached_chunk_name,
    is_own_cache_name,
    is_own_name,
    temp_name,
)
from video_analyzer.studio.project_models import StudioProject, StudioProjectPatchRequest
from video_analyzer.studio.project_store import StudioProjectStore

FINGERPRINT = "0123456789abcdef" * 4
CHUNK = VideoChunk(3, 330.0, 450.0, Path("chunk3.mp4"), 4.0)
ANSWER = PhysicalChunkResult(
    white_attack_direction="left",
    physical_events=[seen(3.5, "SHOT_SAVED", location_x=80.0, location_y=40.0)],
    time_anchors=[heard(1.0, PERIOD_START)],
)


@pytest.fixture
def studio(tmp_path: Path) -> Iterator[FakeStudio]:
    studio = FakeStudio(tmp_path / "projects")
    yield studio
    studio.manager.shutdown()


@pytest.fixture
def project_id(studio: FakeStudio) -> UUID:
    return studio.add_project()


def _folder(studio: FakeStudio, project_id: UUID) -> Path:
    return studio.store.project_dir(project_id) / PASS1_CACHE_DIRNAME


def _names(studio: FakeStudio, project_id: UUID) -> list[str]:
    folder = _folder(studio, project_id)
    return sorted(path.name for path in folder.iterdir()) if folder.is_dir() else []


def _cache(studio: FakeStudio, project_id: UUID, fingerprint: str = FINGERPRINT) -> Pass1Cache:
    cache = Pass1Cache(studio.store, project_id)
    cache.open(fingerprint, 6)
    return cache


def _fail_in_pass_2(studio: FakeStudio, project_id: UUID) -> StudioProject:
    """Run an analysis that breaks after its paid first pass."""

    def fail(*_: Any, **__: Any) -> None:
        raise RuntimeError("no memory left")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(DualPass2, "run", fail)
        studio.manager.start(project_id, StudioAnalyzeRequest())
        project = studio.wait(project_id)
    assert project.analysis_state.status == "failed"
    studio.vision.prompts.clear()
    return project


def _asked(studio: FakeStudio) -> list[int]:
    """Return the chunks that the model had to watch since the failure."""
    return sorted(studio.vision.prompts)


def _calls(draft: StudioAnalysisDraft) -> int:
    return draft.diagnostics.gemini_usage.pass1.usage.call_count


# --------------------------------------------------------------------- the stored answers


def test_an_answer_is_stored_without_its_price(studio: FakeStudio, project_id: UUID) -> None:
    cache = _cache(studio, project_id)
    paid = ANSWER.model_copy(update={"token_usage": FakeVision().analyze(CHUNK, "").token_usage})

    cache.save(CHUNK, "prompt", paid)
    loaded = cache.load(CHUNK, "prompt")

    assert loaded == ANSWER
    assert loaded is not None
    assert loaded.token_usage is None
    assert cache.hits == 1
    assert _names(studio, project_id) == [cached_chunk_name(FINGERPRINT, 3)]


def test_there_is_no_answer_before_the_first_one(studio: FakeStudio, project_id: UUID) -> None:
    cache = _cache(studio, project_id)

    assert cache.load(CHUNK, "prompt") is None
    assert cache.hits == 0


@pytest.mark.parametrize(
    ("chunk", "prompt"),
    [
        (CHUNK, "another prompt"),
        (VideoChunk(3, 331.0, 450.0, Path("c.mp4"), 4.0), "prompt"),
        (VideoChunk(3, 330.0, 449.0, Path("c.mp4"), 4.0), "prompt"),
        (VideoChunk(4, 330.0, 450.0, Path("c.mp4"), 4.0), "prompt"),
    ],
)
def test_an_answer_to_another_question_is_not_used(
    studio: FakeStudio, project_id: UUID, chunk: VideoChunk, prompt: str
) -> None:
    cache = _cache(studio, project_id)
    cache.save(CHUNK, "prompt", ANSWER)

    assert cache.load(chunk, prompt) is None
    assert cache.hits == 0


@pytest.mark.parametrize(
    "damage",
    [
        lambda text: text[: len(text) // 2],
        lambda _: "",
        lambda _: "[]",
        lambda text: text.replace('"schemaVersion":"1.0"', '"schemaVersion":"0.9"'),
        lambda text: text.replace('"confidence":0.9', '"confidence":9'),
    ],
)
def test_a_damaged_answer_is_not_used(
    studio: FakeStudio,
    project_id: UUID,
    caplog: pytest.LogCaptureFixture,
    damage: Callable[[str], str],
) -> None:
    cache = _cache(studio, project_id)
    cache.save(CHUNK, "prompt", ANSWER)
    path = _folder(studio, project_id) / cached_chunk_name(FINGERPRINT, 3)
    path.write_text(damage(path.read_text("utf-8")), "utf-8")

    with caplog.at_level(logging.WARNING):
        assert cache.load(CHUNK, "prompt") is None
    assert "chunk 3 is not used" in caplog.text


def test_an_answer_of_another_run_under_the_same_name_is_not_used(
    studio: FakeStudio, project_id: UUID
) -> None:
    _cache(studio, project_id).save(CHUNK, "prompt", ANSWER)

    # Names only have the first half of the fingerprint.
    assert _cache(studio, project_id, FINGERPRINT[:32] + "f" * 32).load(CHUNK, "prompt") is None


def test_an_answer_that_cannot_be_stored_does_not_stop_the_analysis(
    studio: FakeStudio,
    project_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    write = StudioProjectStore.write_own_file

    def refuse(store: StudioProjectStore, owner: UUID, data: bytes, *names: str) -> None:
        if names[0] == PASS1_CACHE_DIRNAME:
            raise StudioProjectStorageError("disk full")
        write(store, owner, data, *names)

    monkeypatch.setattr(StudioProjectStore, "write_own_file", refuse)

    with caplog.at_level(logging.WARNING):
        draft = studio.analyze(project_id)

    assert len(draft.events) == 2
    assert "is not kept: disk full" in caplog.text


def test_opening_deletes_the_answers_of_other_runs(studio: FakeStudio, project_id: UUID) -> None:
    _cache(studio, project_id).save(CHUNK, "prompt", ANSWER)
    late = VideoChunk(9, 990.0, 1000.0, Path("chunk9.mp4"), 4.0)
    _cache(studio, project_id).save(late, "prompt", ANSWER)
    leftover = _folder(studio, project_id) / temp_name(cached_chunk_name(FINGERPRINT, 4))
    leftover.write_bytes(b"left by a crash")

    _cache(studio, project_id)
    same_run = _names(studio, project_id)
    _cache(studio, project_id, "f" * 64)

    # The video has six chunks, so there is no tenth one any more.
    assert same_run == [cached_chunk_name(FINGERPRINT, 3)]
    assert _names(studio, project_id) == []


# --------------------------------------------------------------------- what an answer depends on


def test_the_fingerprint_covers_the_video_and_the_request(tmp_path: Path) -> None:
    video = tmp_path / "review.mp4"
    video.write_bytes(b"review")
    probe, timeline = video_probe(), period_map((1, 600.0))
    request = {"model": "m", "thinkingLevel": "LOW", "chunkDurationSec": 120}
    first = run_fingerprint(video, probe, timeline, request)
    stat = video.stat()

    others = [
        run_fingerprint(video, video_probe(duration_sec=99.0), timeline, request),
        run_fingerprint(video, probe, period_map((1, 300.0), (2, 300.0)), request),
        *(
            run_fingerprint(video, probe, timeline, request | change)
            for change in ({"model": "n"}, {"thinkingLevel": None}, {"chunkDurationSec": 90})
        ),
    ]
    os.utime(video, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    others.append(run_fingerprint(video, probe, timeline, request))
    video.write_bytes(b"longer review")
    os.utime(video, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    others.append(run_fingerprint(video, probe, timeline, request))
    video.write_bytes(b"review")
    os.utime(video, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    assert run_fingerprint(video, probe, timeline, request) == first
    assert len({first, *others}) == len(others) + 1


def test_the_model_and_its_thinking_level_belong_to_the_request() -> None:
    analyzer = GeminiDualPass1Analyzer(api_key="key", model_name="m", thinking_level="HIGH")

    assert analyzer.identity == {"model": "m", "thinkingLevel": "HIGH"}


# --------------------------------------------------------------------- analyses


def test_the_next_analysis_does_not_pay_for_the_answers_again(
    studio: FakeStudio, project_id: UUID
) -> None:
    _fail_in_pass_2(studio, project_id)
    chunks = len(_names(studio, project_id))

    draft = studio.analyze(project_id)

    assert chunks > 1
    assert _asked(studio) == []
    assert draft.diagnostics.pass1_chunks_processed == chunks
    assert draft.diagnostics.pass1_cached_chunks == chunks
    assert _calls(draft) == 0
    assert [event.video_time_sec for event in draft.events] == [100.0, 130.0]
    # The saved draft needs no answers any more.
    assert not _folder(studio, project_id).exists()


def test_only_the_missing_and_damaged_answers_are_paid_for(
    studio: FakeStudio, project_id: UUID
) -> None:
    _fail_in_pass_2(studio, project_id)
    names = _names(studio, project_id)
    (_folder(studio, project_id) / names[1]).write_text("{", "utf-8")
    (_folder(studio, project_id) / names[3]).unlink()

    draft = studio.analyze(project_id)

    assert _asked(studio) == [1, 3]
    assert draft.diagnostics.pass1_cached_chunks == len(names) - 2
    assert _calls(draft) == 2


def test_a_cached_analysis_has_the_same_result(studio: FakeStudio, project_id: UUID) -> None:
    fresh = studio.analyze(studio.add_project())
    _fail_in_pass_2(studio, project_id)

    cached = studio.analyze(project_id)

    def facts(draft: StudioAnalysisDraft) -> list[tuple[Any, ...]]:
        events = [
            (event.event_name, event.team_side, event.video_time_sec, event.match_lineup_id)
            for event in draft.events
        ]
        return [*events, *((item.type, item.video_time_sec) for item in draft.time_anchors)]

    assert facts(cached) == facts(fresh)


def test_a_cancelled_analysis_leaves_its_answers(studio: FakeStudio, project_id: UUID) -> None:
    gate = VisionGate(studio)
    studio.manager.start(project_id, StudioAnalyzeRequest())
    gate.wait_until_reached()
    gate.open_when_cancelled()
    studio.manager.cancel(project_id)
    assert studio.wait(project_id).analysis_state.status == "cancelled"
    kept = len(_names(studio, project_id))
    studio.vision.prompts.clear()

    draft = studio.analyze(project_id)

    assert kept > 0
    assert draft.diagnostics.pass1_cached_chunks == kept
    assert len(_asked(studio)) == draft.diagnostics.pass1_chunks_processed - kept


def test_the_answers_survive_a_restart(studio: FakeStudio, project_id: UUID) -> None:
    _fail_in_pass_2(studio, project_id)
    studio.store.update(project_id, lambda project: project.with_analysis(status="processing"))
    restarted = StudioProjectStore(studio.store.project_dir(project_id).parent)

    manager = studio.build_manager(StudioAnalysisStore(restarted))
    try:
        assert restarted.get(project_id).analysis_state.status == "failed"
        assert _names(studio, project_id)
        manager.start(project_id, StudioAnalyzeRequest())
        studio.manager, studio.store = manager, restarted
        assert studio.wait(project_id).analysis_state.status == "completed"
    finally:
        manager.shutdown()

    assert _asked(studio) == []


def _change_the_model(studio: FakeStudio, _: UUID) -> None:
    type(studio.vision).identity = property(  # type: ignore[assignment,method-assign]
        lambda _: {"model": "another"}
    )


def _change_the_video(studio: FakeStudio, project_id: UUID) -> None:
    path = studio.store.project_dir(project_id) / REVIEW_VIDEO_FILENAME
    path.write_bytes(b"another review video")


def _change_the_prompt(studio: FakeStudio, project_id: UUID) -> None:
    payload = studio_payload()
    for definition in payload["eventDefinitions"]:
        if definition["name"] == "Exclusion":
            definition["penaltyDurationSeconds"] = 25
    studio.store.patch(project_id, StudioProjectPatchRequest(studio_snapshot=payload))


@pytest.mark.parametrize("change", [_change_the_model, _change_the_video, _change_the_prompt])
def test_answers_about_something_else_are_never_used(
    tmp_path: Path, change: Callable[[FakeStudio, UUID], None]
) -> None:
    class ChangingVision(FakeVision):
        """A model of its own for the test, whose name may change."""

    known = open_play_vision(seen(100.0, "STEAL"))
    studio = FakeStudio(tmp_path / "projects", ChangingVision(known.events, known.anchors))
    try:
        project_id = studio.add_project()
        _fail_in_pass_2(studio, project_id)

        change(studio, project_id)
        draft = studio.analyze(project_id)
    finally:
        studio.manager.shutdown()

    assert draft.diagnostics.pass1_cached_chunks == 0
    assert len(_asked(studio)) == _calls(draft) == draft.diagnostics.pass1_chunks_processed


def test_an_analysis_works_without_its_cache(
    studio: FakeStudio, project_id: UUID, tmp_path: Path
) -> None:
    footage = tmp_path / "footage"
    footage.mkdir()
    (footage / "only.mov").write_bytes(b"only copy")
    link_folder(_folder(studio, project_id), footage)

    draft = studio.analyze(project_id)

    assert draft.diagnostics.pass1_cached_chunks == 0
    assert [path.name for path in footage.iterdir()] == ["only.mov"]


# --------------------------------------------------------------------- the folder


def test_a_new_review_video_deletes_the_answers_about_the_old_one(
    studio: FakeStudio, project_id: UUID, tmp_path: Path
) -> None:
    _fail_in_pass_2(studio, project_id)
    video = tmp_path / "new.mp4"
    video.write_bytes(b"new")

    studio.store.publish_review(project_id, video, lambda project: project)

    assert not _folder(studio, project_id).exists()


@pytest.mark.parametrize(
    ("name", "is_own"),
    [
        (cached_chunk_name(FINGERPRINT, 0), True),
        (cached_chunk_name(FINGERPRINT, 12345), True),
        (temp_name(cached_chunk_name(FINGERPRINT, 0)), True),
        ("0123.0000.json", False),
        (f"{FINGERPRINT[:32]}.json", False),
        ("goal.mov", False),
        ("notes.json", False),
    ],
)
def test_only_names_of_the_service_are_its_own(name: str, is_own: bool) -> None:
    assert is_own_cache_name(name) == is_own
    assert is_own_name(PASS1_CACHE_DIRNAME)


def test_a_project_is_deleted_with_its_answers(studio: FakeStudio, project_id: UUID) -> None:
    _fail_in_pass_2(studio, project_id)

    studio.store.delete(project_id)

    assert not studio.store.project_dir(project_id).exists()


def test_foreign_files_among_the_answers_are_never_deleted(
    studio: FakeStudio, project_id: UUID
) -> None:
    _fail_in_pass_2(studio, project_id)
    foreign = _folder(studio, project_id) / "best goal.mov"
    foreign.write_bytes(b"only copy")

    with pytest.raises(StudioProjectBusyError, match="_pass1_cache/best goal.mov"):
        studio.store.delete(project_id)
    studio.analyze(project_id)

    assert _names(studio, project_id) == ["best goal.mov"]
    assert foreign.read_bytes() == b"only copy"


def test_footage_named_like_an_answer_is_never_deleted(
    studio: FakeStudio, project_id: UUID
) -> None:
    _cache(studio, project_id).save(CHUNK, "prompt", ANSWER)
    footage = _folder(studio, project_id) / cached_chunk_name(uuid4().hex, 7)
    footage.write_bytes(b"only copy")
    clip = make_clip(footage)
    studio.store.update(
        project_id, lambda project: project.model_copy(update={"period_clips": [clip]})
    )

    studio.store.drop_pass1_cache(project_id)

    assert _names(studio, project_id) == [footage.name]
    assert footage.read_bytes() == b"only copy"


def test_answers_that_cannot_be_deleted_are_only_reported(
    studio: FakeStudio,
    project_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _cache(studio, project_id).save(CHUNK, "prompt", ANSWER)

    def refuse(*_: Any, **__: Any) -> None:
        raise PermissionError(13, "in use")

    monkeypatch.setattr(Path, "unlink", refuse)
    with caplog.at_level(logging.WARNING):
        studio.store.drop_pass1_cache(project_id)

    assert "are still there" in caplog.text
