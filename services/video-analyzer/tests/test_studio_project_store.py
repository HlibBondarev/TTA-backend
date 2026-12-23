"""Match Studio project persistence: atomicity, crash recovery and path safety (#277)."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from tests.protocol_support import studio_payload
from tests.studio_support import (
    create_request,
    make_clip,
    make_segment,
    make_segment_map,
    parsed_protocol,
    source_file,
)
from video_analyzer.studio import project_store
from video_analyzer.studio.errors import (
    StudioProjectBusyError,
    StudioProjectNotFoundError,
    StudioProjectStorageError,
)
from video_analyzer.studio.project_models import (
    StudioPeriodClip,
    StudioProject,
    StudioProjectPatchRequest,
)
from video_analyzer.studio.project_store import (
    INTERRUPTED_STITCH_MESSAGE,
    PROJECT_FILENAME,
    REVIEW_VIDEO_FILENAME,
    STITCH_TMP_DIRNAME,
    StudioProjectStore,
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "проєкти"


@pytest.fixture
def store(root: Path) -> StudioProjectStore:
    return StudioProjectStore(root)


def _patch(**values: Any) -> StudioProjectPatchRequest:
    return StudioProjectPatchRequest(**values)


def _set_stitch(store: StudioProjectStore, project_id: UUID, **changes: Any) -> StudioProject:
    return store.update(project_id, lambda project: project.with_stitch(**changes))


def _stitched_project(store: StudioProjectStore, *clips: StudioPeriodClip) -> StudioProject:
    """Store a project whose review video was made from the given 10-second clips."""
    project = store.create(create_request(clips))
    segments = [
        make_segment(clip, 10.0 * index, 10.0 * (index + 1), index)
        for index, clip in enumerate(project.period_clips)
    ]
    return _set_stitch(
        store, project.project_id, status="completed", segment_map=make_segment_map(*segments)
    )


# --------------------------------------------------------------------- persistence


def test_project_survives_a_restart_unchanged(store: StudioProjectStore, root: Path) -> None:
    assert not root.exists()
    clips = [make_clip("D:/Матчі/3-період(ч-2).MOV", 3, 1), make_clip("D:/Матчі/1.MOV", 1)]
    protocol = parsed_protocol()

    created = store.create(create_request(clips, notes="Фінал", protocol=protocol))

    path = root / str(created.project_id) / PROJECT_FILENAME
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["schemaVersion"] == "1.0"
    assert document["notes"] == "Фінал"
    assert document["stitchState"]["status"] == "not_started"
    assert document["matchId"] == document["studioSnapshot"]["match"]["id"]
    assert [clip["periodNumber"] for clip in document["periodClips"]] == [1, 3]
    assert os.listdir(path.parent) == [PROJECT_FILENAME]
    assert StudioProjectStore(root).get(created.project_id) == created


def test_given_project_id_is_used_once(store: StudioProjectStore) -> None:
    project_id, request = uuid4(), create_request()

    assert store.create(request, project_id).project_id == project_id
    with pytest.raises(StudioProjectBusyError, match="already exists"):
        store.create(request, project_id)


def test_summaries_list_the_latest_change_first_and_skip_foreign_files(
    store: StudioProjectStore, root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert store.list_summaries() == []
    older = store.create(create_request([make_clip("a")]))
    newer = store.create(create_request(studio_snapshot=studio_payload(guestLineup=[])))
    store.patch(older.project_id, _patch(notes="checked"))
    damaged = store.create(create_request()).project_id
    (root / str(damaged) / PROJECT_FILENAME).write_text("{", encoding="utf-8")
    (root / "notes.txt").write_text("not a project", encoding="utf-8")
    (root / str(uuid4())).mkdir()

    with caplog.at_level(logging.WARNING):
        summaries = store.list_summaries()

    assert [summary.project_id for summary in summaries] == [older.project_id, newer.project_id]
    assert summaries[0].clip_count == 1
    assert (summaries[1].mode, summaries[1].single_team_side) == ("single_team", "home")
    assert summaries[0].home_team_name == older.studio_snapshot.teams.home.name
    assert str(damaged) in caplog.text


def test_failed_write_keeps_the_previous_version(
    store: StudioProjectStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, patch = store.create(create_request(notes="old")), _patch(notes="new")

    def full_disk(*_: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(project_store.os, "replace", full_disk)
    with pytest.raises(StudioProjectStorageError, match="No space left on device"):
        store.patch(project.project_id, patch)
    monkeypatch.undo()

    assert store.get(project.project_id) == project
    assert os.listdir(root / str(project.project_id)) == [PROJECT_FILENAME]


@pytest.mark.parametrize(("blocked_attempts", "is_saved"), [(3, True), (100, False)])
def test_file_locked_for_a_moment_is_replaced_on_a_later_attempt(
    store: StudioProjectStore,
    monkeypatch: pytest.MonkeyPatch,
    blocked_attempts: int,
    is_saved: bool,
) -> None:
    project_id = store.create(create_request(notes="old")).project_id
    patch = _patch(notes="new")
    real_replace, attempts = os.replace, []

    def replace(source: Path, destination: Path) -> None:
        attempts.append(destination)
        if len(attempts) <= blocked_attempts:
            raise PermissionError(13, "Access is denied")
        real_replace(source, destination)

    monkeypatch.setattr(project_store.os, "replace", replace)
    monkeypatch.setattr(project_store, "_REPLACE_RETRY_SEC", 0.0)
    if is_saved:
        store.patch(project_id, patch)
    else:
        with pytest.raises(StudioProjectStorageError, match="Access is denied"):
            store.patch(project_id, patch)

    assert store.get(project_id).notes == ("new" if is_saved else "old")


def test_parallel_changes_are_all_kept(store: StudioProjectStore) -> None:
    project_id = store.create(create_request(notes="")).project_id

    def add_marks() -> None:
        for _ in range(5):
            store.update(
                project_id,
                lambda project: project.model_copy(update={"notes": f"{project.notes}x"}),
            )

    threads = [threading.Thread(target=add_marks) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert store.get(project_id).notes == "x" * 40


# --------------------------------------------------------------------- patch


def test_patch_changes_only_the_fields_that_were_sent(store: StudioProjectStore) -> None:
    protocol = parsed_protocol()
    created = store.create(create_request([make_clip("a")], notes="old", protocol=protocol))

    patched = store.patch(created.project_id, _patch(notes="new"))
    cleared = store.patch(created.project_id, _patch(notes=None, protocol=None))

    assert (patched.notes, patched.protocol) == ("new", protocol)
    assert (cleared.notes, cleared.protocol) == (None, None)
    assert cleared.period_clips == created.period_clips
    assert created.updated_at < patched.updated_at < cleared.updated_at
    assert cleared.created_at == created.created_at
    assert store.get(created.project_id) == cleared


def test_patched_project_is_validated_as_a_whole(store: StudioProjectStore) -> None:
    project = store.create(create_request())
    other_match = studio_payload()
    other_match["match"] = other_match["match"] | {"id": str(uuid4())}
    one_lineup_patch = _patch(studio_snapshot=studio_payload(guestLineup=[]))
    other_match_patch = _patch(studio_snapshot=other_match)

    with pytest.raises(ValidationError, match="lineups of both teams"):
        store.patch(project.project_id, one_lineup_patch)
    with pytest.raises(ValidationError, match="belongs to another match"):
        store.patch(project.project_id, other_match_patch)

    assert store.get(project.project_id) == project


def test_new_mode_replaces_the_side_of_the_old_mode(store: StudioProjectStore) -> None:
    project_id = store.create(create_request(single_team_side="guest")).project_id

    both = store.patch(project_id, _patch(mode="dual_team"))
    home = store.patch(project_id, _patch(mode="single_team", single_team_side="home"))

    assert (both.mode, both.single_team_side) == ("dual_team", None)
    assert (home.mode, home.single_team_side) == ("single_team", "home")


def test_changed_clips_make_the_review_video_stale(store: StudioProjectStore) -> None:
    first, second = make_clip("a", 1), make_clip("b", 2)
    project_id = _stitched_project(store, first, second).project_id

    def is_stale_after(**values: Any) -> bool:
        return store.patch(project_id, _patch(**values)).stitch_state.is_stale

    assert not is_stale_after(notes="unrelated")
    assert not is_stale_after(period_clips=[second, first])
    assert is_stale_after(period_clips=[first])
    assert is_stale_after(notes="still stale")


@pytest.mark.parametrize(
    "change", [{"local_path": "moved"}, {"clip_id": uuid4()}, {"order_in_period": 1}]
)
def test_every_kind_of_clip_change_is_noticed(
    store: StudioProjectStore, change: dict[str, Any]
) -> None:
    clip = make_clip("a")
    project_id = _stitched_project(store, clip).project_id

    patched = store.patch(project_id, _patch(period_clips=[clip.model_copy(update=change)]))

    assert patched.stitch_state.is_stale


def test_clips_of_a_project_without_review_video_are_never_stale(
    store: StudioProjectStore,
) -> None:
    project_id = store.create(create_request()).project_id

    assert not store.patch(project_id, _patch(period_clips=[make_clip("a")])).stitch_state.is_stale


@pytest.mark.parametrize("status", ["queued", "processing"])
def test_clips_are_locked_while_they_are_stitched(store: StudioProjectStore, status: str) -> None:
    project_id = store.create(create_request([make_clip("a")])).project_id
    _set_stitch(store, project_id, status=status)
    clips_patch = _patch(period_clips=[])

    with pytest.raises(StudioProjectBusyError, match="periodClips"):
        store.patch(project_id, clips_patch)
    with pytest.raises(StudioProjectBusyError, match="cancel that first"):
        store.delete(project_id)

    assert store.patch(project_id, _patch(notes="allowed")).notes == "allowed"


# --------------------------------------------------------------------- delete


def test_delete_removes_the_project_but_never_the_source_clips(
    store: StudioProjectStore, root: Path, tmp_path: Path
) -> None:
    source = source_file(tmp_path, "1-період.MOV")
    project_id = store.create(create_request([make_clip(source)])).project_id
    store.review_video_path(project_id).write_bytes(b"review")

    store.delete(project_id)

    assert source.is_file()
    assert os.listdir(root) == []
    with pytest.raises(StudioProjectNotFoundError, match=str(project_id)):
        store.get(project_id)
    with pytest.raises(StudioProjectNotFoundError):
        store.delete(project_id)


def test_project_with_an_open_file_stays_complete(
    store: StudioProjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = store.create(create_request())

    def in_use(*_: object) -> None:
        raise PermissionError(32, "The process cannot access the file")

    monkeypatch.setattr(project_store.os, "replace", in_use)
    with pytest.raises(StudioProjectBusyError, match="in use"):
        store.delete(project.project_id)

    assert store.get(project.project_id) == project


# --------------------------------------------------------------------- damaged files


def _write_garbage(document: dict[str, Any]) -> str:
    return "{not json"


def _use_newer_version(document: dict[str, Any]) -> str:
    return json.dumps(document | {"schemaVersion": "9.0"})


def _use_other_id(document: dict[str, Any]) -> str:
    return json.dumps(document | {"projectId": str(uuid4())})


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_write_garbage, "damaged or has an unsupported version"),
        (_use_newer_version, "damaged or has an unsupported version"),
        (_use_other_id, "contains project"),
    ],
)
def test_unusable_project_is_reported_and_can_be_deleted(
    store: StudioProjectStore, root: Path, damage: Any, message: str
) -> None:
    project_id = store.create(create_request()).project_id
    path = root / str(project_id) / PROJECT_FILENAME
    path.write_text(damage(json.loads(path.read_text(encoding="utf-8"))), encoding="utf-8")

    with pytest.raises(StudioProjectStorageError, match=message):
        store.get(project_id)
    StudioProjectStore(root).delete(project_id)

    assert not path.parent.exists()


def test_unreadable_project_file_is_a_storage_error(
    store: StudioProjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = store.create(create_request()).project_id

    def unplugged(_: Path) -> bytes:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(Path, "read_bytes", unplugged)
    with pytest.raises(StudioProjectStorageError, match="Input/output error"):
        store.get(project_id)


# --------------------------------------------------------------------- crash recovery


@pytest.mark.parametrize("status", ["queued", "processing"])
@pytest.mark.parametrize("has_review", [True, False])
def test_interrupted_stitch_is_failed_after_a_restart(
    store: StudioProjectStore, root: Path, status: str, has_review: bool
) -> None:
    clip = make_clip("a")
    project_id = (
        _stitched_project(store, clip) if has_review else store.create(create_request([clip]))
    ).project_id
    _set_stitch(store, project_id, status=status, stage="transcoding 1/1", progress_percent=5)
    leftovers = root / str(project_id) / STITCH_TMP_DIRNAME
    leftovers.mkdir()
    (leftovers / "seg_0000.mp4").write_bytes(b"partial")

    StudioProjectStore(root)

    # A store that recovers nothing shows what is on disk.
    state = StudioProjectStore(root, recover_interrupted=False).get(project_id).stitch_state
    assert (state.status, state.stage) == ("failed", "failed")
    assert state.error_message == INTERRUPTED_STITCH_MESSAGE
    assert INTERRUPTED_STITCH_MESSAGE == (
        "Stitch was interrupted by a service restart; start stitch again."
    )
    assert state.is_stale is has_review
    assert (state.segment_map is not None) is has_review
    assert not leftovers.exists()


def test_restart_leaves_finished_projects_alone(store: StudioProjectStore, root: Path) -> None:
    stitched = _stitched_project(store, make_clip("a"))
    damaged = store.create(create_request()).project_id
    (root / str(damaged) / PROJECT_FILENAME).write_text("{", encoding="utf-8")
    half_deleted = root / ".deleted-0123"
    half_deleted.mkdir()

    reopened = StudioProjectStore(root)

    assert reopened.get(stitched.project_id) == stitched
    assert not half_deleted.exists()


def test_store_next_to_a_running_service_recovers_only_on_request(
    store: StudioProjectStore, root: Path
) -> None:
    running, own = (store.create(create_request()).project_id for _ in range(2))
    for project_id in (running, own):
        _set_stitch(store, project_id, status="processing")

    second = StudioProjectStore(root, recover_interrupted=False)
    second.recover_interrupted_stitch(own)
    idle = second.recover_interrupted_stitch(own)

    assert store.get(running).stitch_state.status == "processing"
    assert idle.stitch_state.status == "failed"


# --------------------------------------------------------------------- path safety


@pytest.mark.parametrize("project_id", ["../evil", "..", "", "C:/Windows", "a" * 32 + "/.."])
def test_only_uuids_name_a_project_folder(store: StudioProjectStore, project_id: str) -> None:
    with pytest.raises(ValueError, match="badly formed"):
        store.project_dir(project_id)  # type: ignore[arg-type]


def _link_folder(link: Path, target: Path) -> None:
    """Create a folder link; on Windows a junction, which needs no administrator rights."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_link_out_of_the_root_folder_is_not_followed(
    store: StudioProjectStore, root: Path, tmp_path: Path
) -> None:
    outside = StudioProjectStore(tmp_path / "outside")
    project = outside.create(create_request())
    root.mkdir()
    _link_folder(root / str(project.project_id), outside.project_dir(project.project_id))

    with pytest.raises(StudioProjectNotFoundError):
        store.get(project.project_id)
    with pytest.raises(StudioProjectNotFoundError):
        store.delete(project.project_id)

    assert store.list_summaries() == []
    assert outside.get(project.project_id) == project


def test_review_video_lies_in_the_project_folder(store: StudioProjectStore, root: Path) -> None:
    project_id = uuid4()

    path = store.review_video_path(project_id)

    assert path == root.resolve() / str(project_id) / REVIEW_VIDEO_FILENAME
    assert path.name == "match_review_1080p.mp4"


def test_timestamps_are_utc(store: StudioProjectStore) -> None:
    created = store.create(create_request())

    assert created.created_at == created.updated_at
    assert abs(datetime.now(UTC) - created.created_at) < timedelta(minutes=1)
