"""Actor-track labels (#206): schema, jobId guard, OCR-free scoring and the CLI wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from tests.test_actor_refinement_replay import (
    COMMAND,
    make_draft,
    make_records,
)
from tests.test_refined_matching import NEIGHBOUR_ID, SHOOTER_ID
from video_analyzer.cli import main as cli_main
from video_analyzer.eval.actor_refinement_replay import replay_actor_refinement
from video_analyzer.eval.actor_track_labels import (
    ACTOR_TRACK_LABELS_SCHEMA_VERSION,
    ActorTrackLabelError,
    ActorTrackLabels,
    load_actor_track_labels,
    require_matching_run,
    score_actor_tracks,
)
from video_analyzer.eval.pass2_run import (
    Pass2RunManifest,
    Pass2RunManifestError,
    read_manifest,
    write_manifest,
)

JOB_ID = UUID("11111111-1111-4111-8111-111111111111")


def _write_labels(path: Path, labels: dict[str, Any], job_id: object = JOB_ID) -> Path:
    payload = {
        "schemaVersion": ACTOR_TRACK_LABELS_SCHEMA_VERSION,
        "jobId": str(job_id),
        "labels": labels,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _manifest(job_id: UUID) -> Pass2RunManifest:
    return Pass2RunManifest(job_id=job_id, source_job_id=uuid4(), skip_ocr=True, event_count=6)


# ----------------------------------------------------------------------------- loader


def test_load_rejects_event_indices_that_normalize_to_the_same_event(tmp_path: Path) -> None:
    path = _write_labels(tmp_path / "labels.json", {"1": 12, "01": 7})

    with pytest.raises(ActorTrackLabelError, match="Event 1 is labelled more than once"):
        load_actor_track_labels(path)


def test_load_reads_track_ids_and_nulls(tmp_path: Path) -> None:
    path = _write_labels(tmp_path / "labels.json", {"1": 12, "2": None, "10": 0})

    labels = load_actor_track_labels(path)

    assert labels.job_id == JOB_ID
    assert dict(labels.labels) == {1: 12, 2: None, 10: 0}


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        "not json",
        json.dumps({"schemaVersion": 2, "jobId": str(JOB_ID), "labels": {}}),
        json.dumps({"schemaVersion": 1, "labels": {}}),
        json.dumps({"schemaVersion": 1, "jobId": "nope", "labels": {}}),
        json.dumps({"schemaVersion": 1, "jobId": str(JOB_ID), "labels": []}),
        json.dumps({"schemaVersion": 1, "jobId": str(JOB_ID), "labels": {"0": 1}}),
        json.dumps({"schemaVersion": 1, "jobId": str(JOB_ID), "labels": {"x": 1}}),
        json.dumps({"schemaVersion": 1, "jobId": str(JOB_ID), "labels": {"1": -3}}),
        json.dumps({"schemaVersion": 1, "jobId": str(JOB_ID), "labels": {"1": True}}),
        json.dumps({"schemaVersion": 1, "jobId": str(JOB_ID), "labels": {"1": "7"}}),
    ],
)
def test_load_rejects_malformed_files(tmp_path: Path, payload: str) -> None:
    path = tmp_path / "labels.json"
    path.write_text(payload, encoding="utf-8")

    with pytest.raises(ActorTrackLabelError):
        load_actor_track_labels(path)


def test_load_rejects_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ActorTrackLabelError, match="Cannot read"):
        load_actor_track_labels(tmp_path / "absent.json")


# ----------------------------------------------------------------------------- jobId guard


def test_guard_accepts_the_matching_run() -> None:
    labels = ActorTrackLabels(JOB_ID, {1: 3})

    require_matching_run(labels, draft_job_id=str(JOB_ID), manifest=_manifest(JOB_ID))


def test_guard_rejects_a_debug_dir_without_a_run_manifest() -> None:
    labels = ActorTrackLabels(JOB_ID, {1: 3})

    with pytest.raises(ActorTrackLabelError, match="no Pass 2 run manifest"):
        require_matching_run(labels, draft_job_id=str(JOB_ID), manifest=None)


def test_guard_rejects_a_draft_of_another_run() -> None:
    labels = ActorTrackLabels(JOB_ID, {1: 3})

    with pytest.raises(ActorTrackLabelError, match="track ids differ"):
        require_matching_run(labels, draft_job_id=str(uuid4()), manifest=None)


def test_guard_rejects_a_debug_dir_of_another_run() -> None:
    labels = ActorTrackLabels(JOB_ID, {1: 3})
    foreign = _manifest(uuid4())

    with pytest.raises(ActorTrackLabelError, match="debug directory holds job"):
        require_matching_run(labels, draft_job_id=str(JOB_ID), manifest=foreign)


@pytest.mark.parametrize("draft_job_id", [None, "", "not-a-uuid"])
def test_guard_rejects_a_draft_without_a_job_id(draft_job_id: object) -> None:
    with pytest.raises(ActorTrackLabelError, match="no valid jobId"):
        require_matching_run(ActorTrackLabels(JOB_ID, {}), draft_job_id=draft_job_id, manifest=None)


# ----------------------------------------------------------------------------- manifest


def test_manifest_round_trips_and_is_absent_for_old_runs(tmp_path: Path) -> None:
    assert read_manifest(tmp_path) is None
    manifest = _manifest(JOB_ID)

    write_manifest(tmp_path, manifest)

    assert read_manifest(tmp_path) == manifest


def test_manifest_rejects_a_corrupt_file(tmp_path: Path) -> None:
    (tmp_path / "pass2_run.json").write_text("{}", encoding="utf-8")

    with pytest.raises(Pass2RunManifestError):
        read_manifest(tmp_path)


# ----------------------------------------------------------------------------- scoring


def _replay() -> Any:
    return replay_actor_refinement(make_draft(), make_records())


def test_score_compares_baseline_and_refined_picks_with_the_true_tracks() -> None:
    labels = ActorTrackLabels(
        JOB_ID,
        {
            1: SHOOTER_ID,  # baseline picked the neighbour; refinement finds the shooter
            2: NEIGHBOUR_ID,  # both keep the neighbour
            3: 4,  # pre-#183 record: baseline only
            4: 1,  # goalkeeper role: nothing to score
            5: None,  # true actor untracked: excluded
            9: 3,  # no such event
        },
    )

    score = score_actor_tracks(_replay(), labels)

    assert [(r.event_index, r.baseline_correct, r.refined_correct) for r in score.rows] == [
        (1, False, True),
        (2, True, True),
        (3, True, None),
    ]
    assert (score.baseline.numerator, score.baseline.denominator) == (2, 3)
    assert (score.refined.numerator, score.refined.denominator) == (2, 2)
    assert score.untracked_events == (5,)
    assert score.unscorable_events == (4,)
    assert score.unknown_events == (9,)
    assert score.to_dict()["refinedTop1Accuracy"] == 1.0
    assert "Baseline top-1: 66.7% (2/3)" in score.render_lines()[1]


def test_score_without_labelled_events_is_not_a_number() -> None:
    score = score_actor_tracks(_replay(), ActorTrackLabels(JOB_ID, {}))

    assert score.baseline.value is None
    assert score.to_dict()["baselineTop1Accuracy"] is None


# ----------------------------------------------------------------------------- CLI


def _cli_inputs(tmp_path: Path, draft_job: UUID = JOB_ID) -> tuple[Path, Path]:
    debug_dir = tmp_path / "debug"
    debug_dir.mkdir()
    for index, record in make_records().items():
        (debug_dir / f"event_{index:03d}_pass2.json").write_text(json.dumps(record), "utf-8")
    draft = tmp_path / "draft.json"
    draft.write_text(json.dumps({**make_draft(), "jobId": str(draft_job)}), "utf-8")
    return draft, debug_dir


def _cli_args(draft: Path, debug_dir: Path, labels: Path, *extra: str) -> list[str]:
    return [
        COMMAND,
        "--draft",
        str(draft),
        "--debug-dir",
        str(debug_dir),
        "--actor-labels",
        str(labels),
        *extra,
    ]


def test_cli_reports_ocr_free_accuracy_for_the_matching_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, debug_dir = _cli_inputs(tmp_path)
    write_manifest(debug_dir, _manifest(JOB_ID))
    labels = _write_labels(tmp_path / "labels.json", {"1": SHOOTER_ID, "2": NEIGHBOUR_ID})
    out = tmp_path / "summary.json"

    status = cli_main(_cli_args(draft, debug_dir, labels, "--json-out", str(out)))

    assert status == 0
    assert "Refined top-1:  100.0% (2/2)" in capsys.readouterr().out
    score = json.loads(out.read_text("utf-8"))["actorTrackScore"]
    assert (score["baselineTop1Correct"], score["refinedTop1Correct"]) == (1, 2)


def test_cli_refuses_labels_of_another_run_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, debug_dir = _cli_inputs(tmp_path, draft_job=uuid4())
    labels = _write_labels(tmp_path / "labels.json", {"1": SHOOTER_ID})
    out = tmp_path / "summary.json"

    status = cli_main(_cli_args(draft, debug_dir, labels, "--json-out", str(out)))

    assert status == 2
    assert "track ids differ" in capsys.readouterr().err
    assert not out.exists()


def test_cli_refuses_a_debug_dir_manifest_of_another_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, debug_dir = _cli_inputs(tmp_path)
    write_manifest(debug_dir, _manifest(uuid4()))
    labels = _write_labels(tmp_path / "labels.json", {"1": SHOOTER_ID})

    status = cli_main(_cli_args(draft, debug_dir, labels))

    assert status == 2
    assert "debug directory holds job" in capsys.readouterr().err


def test_cli_never_overwrites_the_run_manifest_with_the_report(tmp_path: Path) -> None:
    draft, debug_dir = _cli_inputs(tmp_path)
    write_manifest(debug_dir, _manifest(JOB_ID))
    manifest_path = debug_dir / "pass2_run.json"
    before = manifest_path.read_bytes()
    labels = _write_labels(tmp_path / "labels.json", {"1": SHOOTER_ID})

    status = cli_main(_cli_args(draft, debug_dir, labels, "--json-out", str(manifest_path)))

    assert status == 2
    assert manifest_path.read_bytes() == before


def test_cli_never_overwrites_the_labels_file(tmp_path: Path) -> None:
    draft, debug_dir = _cli_inputs(tmp_path)
    write_manifest(debug_dir, _manifest(JOB_ID))
    labels = _write_labels(tmp_path / "labels.json", {"1": SHOOTER_ID})
    before = labels.read_bytes()

    status = cli_main(_cli_args(draft, debug_dir, labels, "--json-out", str(labels)))

    assert status == 2
    assert labels.read_bytes() == before


def test_cli_without_actor_labels_is_unchanged(tmp_path: Path) -> None:
    draft, debug_dir = _cli_inputs(tmp_path)
    out = tmp_path / "summary.json"

    status = cli_main(
        [COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir), "--json-out", str(out)]
    )

    assert status == 0
    assert "actorTrackScore" not in json.loads(out.read_text("utf-8"))
