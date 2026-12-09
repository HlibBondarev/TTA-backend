"""Offline replay of the #183 refined actor matching on persisted Pass 2 per-frame evidence."""

from __future__ import annotations

import copy
import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.test_refined_matching import (
    EVENT_TIME,
    NEIGHBOUR_ID,
    RELEASE_TIME,
    SHOOTER_ID,
    _ball_path,
    _evidence,
    _hint,
    _sample,
    _times,
)
from video_analyzer.cli import main as cli_main
from video_analyzer.eval.actor_refinement_replay import (
    BALL_FILTER_STATIC,
    STATUS_GOALKEEPER_ROLE,
    STATUS_INVALID_FRAME_EVIDENCE,
    STATUS_NO_FRAME_EVIDENCE,
    STATUS_NO_RECORD,
    STATUS_REFINED,
    ActorRefinementReplay,
    LabelMatch,
    PickProvenance,
    RefinementRow,
    compare_ball_filter,
    replay_actor_refinement,
    static_ball_filter,
    with_role_window,
)
from video_analyzer.eval.schema import FullMatchGroundTruth
from video_analyzer.pass2.refined_matching import (
    DEFAULT_SEARCH_WINDOW,
    MIN_REFINED_SCORE,
    TIME_SOURCE_BALL_RELEASE,
    TIME_SOURCE_PASS1,
    BoxSample,
    CandidateSample,
    FrameEvidence,
    RefinedCandidate,
    RefinedMatch,
    SceneEvidence,
    TimeRefinement,
)
from video_analyzer.pass2.scene_filter import FrameWarp
from video_analyzer.sport.profile import DEFAULT_BALL_FILTER_SPEC, Pass2Window, WaterPoloProfile

COMMAND = "replay-actor-refinement"
_PASS1_TIME = TimeRefinement(EVENT_TIME, EVENT_TIME, TIME_SOURCE_PASS1, DEFAULT_SEARCH_WINDOW)
ID_PREFIX = "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f"
SHOT, STEAL, SAVE, GOAL = "54", "51", "55", "57"
NAMES = {SHOT: "Shot on Goal", STEAL: "Steal", SAVE: "Save", GOAL: "Goal"}
LATER_TIME = 300.0

# Event index -> expected status.
EXPECTED_STATUS = {
    1: STATUS_REFINED,
    2: STATUS_REFINED,
    3: STATUS_NO_FRAME_EVIDENCE,
    4: STATUS_GOALKEEPER_ROLE,
    5: STATUS_NO_RECORD,
    6: STATUS_INVALID_FRAME_EVIDENCE,
}


def _event(suffix: str, time_sec: float, *, cap: int | None = None) -> dict[str, Any]:
    return {
        "eventDefinitionId": ID_PREFIX + suffix,
        "eventName": NAMES[suffix],
        "isPositive": True,
        "isShot": suffix in (SHOT, GOAL),
        "periodNumber": 1,
        "videoTimeSec": time_sec,
        "matchLineupId": "lineup" if cap is not None else None,
        "resolvedCapNumber": cap,
        "needsReview": cap is None,
        "reviewReasons": [],
    }


def make_draft() -> dict[str, Any]:
    return {
        "events": [
            _event(SHOT, EVENT_TIME, cap=2),
            _event(STEAL, EVENT_TIME),
            _event(GOAL, LATER_TIME),
            _event(SAVE, LATER_TIME + 1.0, cap=1),
            _event(STEAL, LATER_TIME + 50.0),
            _event(STEAL, LATER_TIME + 80.0),
        ],
        "timeAnchors": [],
    }


def _record(index: int, track_id: int | None, cap: int | None, **extra: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "eventIndex": index,
        "matchedTracklet": None if track_id is None else {"trackId": track_id},
        "ocr": None if cap is None else {"resolvedCapNumber": cap},
    }
    record.update(extra)
    return record


def make_records() -> dict[int, dict[str, Any]]:
    invalid = _evidence().to_dict()
    invalid["schemaVersion"] = 99
    return {
        # Boxed neighbour picked on one frame; the ball carrier is the shooter.
        1: _record(1, NEIGHBOUR_ID, 2, frameEvidence=_evidence().to_dict()),
        # Non-ball event without ball evidence: refined keeps the boxed track.
        2: _record(
            2, NEIGHBOUR_ID, 12, frameEvidence=_evidence(_hint(is_shot=False), ball=()).to_dict()
        ),
        # Pre-#183 record: no frameEvidence block.
        3: _record(3, 4, 5),
        4: _record(4, None, None, goalkeeperAttribution={"capNumber": 1}),
        6: _record(6, 3, 9, frameEvidence=invalid),
    }


def make_truth() -> FullMatchGroundTruth:
    labels = [
        (RELEASE_TIME, SHOT, 11),
        (EVENT_TIME, STEAL, 12),
        (LATER_TIME, GOAL, 5),
    ]
    return FullMatchGroundTruth.model_validate(
        {
            "schemaVersion": "1.0-ground-truth",
            "periods": [
                {
                    "periodNumber": 1,
                    "whistleStartSec": 0.0,
                    "clockStartFirstTouchSec": 1.0,
                    "periodEndSec": 600.0,
                }
            ],
            "groundTruthEvents": [
                {
                    "source": f"label_{position}",
                    "videoTimeSec": time_sec,
                    "eventDefinitionId": ID_PREFIX + suffix,
                    "capNumber": cap,
                }
                for position, (time_sec, suffix, cap) in enumerate(labels)
            ],
        }
    )


def _replay():
    return replay_actor_refinement(make_draft(), make_records(), truth=make_truth())


def _row(replay, index: int):
    return next(row for row in replay.rows if row.event_index == index)


# ------------------------------------------------------------------------------ replay


def test_every_event_gets_the_expected_status() -> None:
    replay = _replay()

    assert {row.event_index: row.status for row in replay.rows} == EXPECTED_STATUS


def test_changed_pick_is_reported_and_left_unscored() -> None:
    row = _row(_replay(), 1)

    assert row.baseline_track_id == NEIGHBOUR_ID
    assert row.refined_track_id == SHOOTER_ID
    assert row.changed is True
    assert row.baseline_correct is False
    assert row.refined_correct is None
    assert row.carrier_decisive is True


def test_kept_pick_inherits_the_baseline_verdict() -> None:
    row = _row(_replay(), 2)

    assert row.changed is False
    assert row.baseline_correct is True
    assert row.refined_correct is True


def test_event_time_errors_use_the_nearest_label() -> None:
    row = _row(_replay(), 1)

    assert row.time_error_before == pytest.approx(RELEASE_TIME - EVENT_TIME)
    assert row.time_error_after == pytest.approx(0.0)


def test_pre_183_records_still_score_the_baseline_but_make_the_replay_incomplete() -> None:
    replay = _replay()
    row = _row(replay, 3)

    assert row.baseline_correct is True
    assert row.refined_correct is None
    assert replay.complete is False
    assert [r.event_index for r in replay.incomplete_rows] == [3, 5, 6]


def test_goalkeeper_role_events_are_skipped_without_making_the_replay_incomplete() -> None:
    row = _row(_replay(), 4)

    assert row.has_baseline is False
    assert row.evaluated is False


def test_summary_metrics() -> None:
    summary = _replay().to_dict()

    assert summary["evaluatedEvents"] == 2
    assert summary["pickChangedEventIndices"] == [1]
    assert summary["autoConfirmPickChangedEventIndices"] == [1]
    assert summary["carrierDecisiveShotEventIndices"] == [1]
    assert summary["baselineTop1Correct"] == 2
    assert summary["baselineTop1Labelled"] == 3
    assert summary["baselineTop1EvaluatedAccuracy"] == 0.5
    assert summary["refinedTop1KnownCorrect"] == 1
    assert summary["refinedTop1Known"] == 1
    assert summary["meanTimeErrorBeforeSec"] == 0.25
    assert summary["meanTimeErrorAfterSec"] == 0.0


def test_unscored_replay_reports_no_accuracy() -> None:
    summary = replay_actor_refinement(make_draft(), make_records()).to_dict()

    assert summary["baselineTop1Accuracy"] is None
    assert summary["refinedTop1KnownAccuracy"] is None
    assert summary["meanTimeErrorBeforeSec"] is None


def test_replay_is_idempotent_and_never_mutates_its_inputs() -> None:
    draft, records = make_draft(), make_records()
    draft_before, records_before = copy.deepcopy(draft), copy.deepcopy(records)

    first = replay_actor_refinement(draft, records, truth=make_truth()).to_dict()
    second = replay_actor_refinement(draft, records, truth=make_truth()).to_dict()

    assert first == second
    assert draft == draft_before
    assert records == records_before


BASE_TRACK, OTHER_TRACK = 5, 9


def _row_with(
    picks: PickProvenance, caps: frozenset[int], refined: RefinedMatch | None = None
) -> RefinementRow:
    return RefinementRow(
        event_index=1,
        event_name="Steal",
        status=STATUS_REFINED,
        pass1_time_sec=EVENT_TIME,
        picks=picks,
        refined=refined,
        label=LabelMatch(nearest_time_sec=EVENT_TIME + 1.0, accepted_caps=caps),
    )


def _refined_pick(track_id: int, score: float) -> RefinedMatch:
    candidate = RefinedCandidate(track_id, 0.0, 0.0, 0.0, 0.0, 0.0, score)
    return RefinedMatch(time=_PASS1_TIME, candidates=(candidate,))


def test_cap_less_label_is_unscored_but_keeps_its_time_error() -> None:
    row = _row_with(PickProvenance(BASE_TRACK, BASE_TRACK, 7, ocr_ran=True), frozenset())

    assert row.baseline_correct is None
    assert row.refined_correct is None
    assert row.time_error_before == pytest.approx(1.0)
    assert ActorRefinementReplay(rows=[row], scored=True).baseline_accuracy.denominator == 0


def test_ocr_without_a_cap_is_wrong_when_the_label_accepts_a_cap() -> None:
    row = _row_with(PickProvenance(BASE_TRACK, BASE_TRACK, None, ocr_ran=True), frozenset({7}))

    assert row.baseline_correct is False
    assert row.refined_correct is False


def test_skipped_ocr_leaves_the_pick_unscored() -> None:
    # e.g. no usable crops: the pipeline never called the cap resolver and wrote "ocr": null.
    row = _row_with(PickProvenance(BASE_TRACK, BASE_TRACK, None, ocr_ran=False), frozenset({7}))

    assert row.baseline_correct is None
    assert row.refined_correct is None


def test_no_pick_at_all_is_a_known_miss() -> None:
    row = _row_with(PickProvenance(None, None, None, ocr_ran=False), frozenset({7}))

    assert row.baseline_correct is False
    assert row.refined_correct is False


@pytest.mark.parametrize("status", [STATUS_NO_RECORD, STATUS_GOALKEEPER_ROLE])
def test_rows_without_a_field_event_baseline_stay_unscored(status: str) -> None:
    row = RefinementRow(
        event_index=1,
        event_name="Save",
        status=status,
        pass1_time_sec=EVENT_TIME,
        label=LabelMatch(nearest_time_sec=EVENT_TIME, accepted_caps=frozenset({7})),
    )

    assert row.baseline_correct is None
    assert row.to_dict()["baselineCorrect"] is None


def test_field_event_record_without_a_pick_is_still_a_miss() -> None:
    row = RefinementRow(
        event_index=1,
        event_name="Steal",
        status=STATUS_NO_FRAME_EVIDENCE,
        pass1_time_sec=EVENT_TIME,
        label=LabelMatch(nearest_time_sec=EVENT_TIME, accepted_caps=frozenset({7})),
    )

    assert row.baseline_correct is False


def test_record_ocr_block_decides_whether_ocr_ran() -> None:
    draft, truth = make_draft(), make_truth()
    skipped = _record(2, NEIGHBOUR_ID, None, frameEvidence=_evidence().to_dict())
    read_nothing = {**skipped, "ocr": {"resolvedCapNumber": None}}

    skipped_row = _row(replay_actor_refinement(draft, {2: skipped}, truth=truth), 2)
    read_row = _row(replay_actor_refinement(draft, {2: read_nothing}, truth=truth), 2)

    assert skipped_row.baseline_correct is None
    assert read_row.baseline_correct is False


@pytest.mark.parametrize(
    "refined",
    [
        None,
        RefinedMatch(time=_PASS1_TIME),
        _refined_pick(OTHER_TRACK, MIN_REFINED_SCORE - 0.01),
        _refined_pick(OTHER_TRACK, 0.0),
    ],
    ids=["no-refined-result", "no-candidate", "below-min-score", "no-evidence"],
)
def test_weak_or_missing_refined_pick_keeps_the_baseline(refined: RefinedMatch | None) -> None:
    row = _row_with(
        PickProvenance(BASE_TRACK, BASE_TRACK, 7, ocr_ran=True), frozenset({7}), refined
    )

    assert row.refined_track_id == BASE_TRACK
    assert row.changed is False
    assert row.refined_correct is True


def test_refined_pick_at_the_min_score_is_accepted() -> None:
    refined = _refined_pick(OTHER_TRACK, MIN_REFINED_SCORE)
    row = _row_with(
        PickProvenance(BASE_TRACK, BASE_TRACK, 7, ocr_ran=True), frozenset({7}), refined
    )

    assert row.refined_track_id == OTHER_TRACK
    assert row.changed is True
    assert row.refined_correct is None  # never OCR'd


def test_flag_on_record_scores_each_pick_only_with_its_own_ocr() -> None:
    # Live refinement replaced the single-frame NEIGHBOUR pick: OCR belongs to the SHOOTER.
    record = _record(
        1, SHOOTER_ID, 11, frameEvidence=_evidence().to_dict(), singleFrameTrackId=NEIGHBOUR_ID
    )

    replay = replay_actor_refinement(make_draft(), {1: record}, truth=make_truth())
    row = _row(replay, 1)

    assert row.baseline_track_id == NEIGHBOUR_ID
    assert row.baseline_cap is None
    assert row.baseline_correct is None  # the single-frame pick was never OCR'd
    assert row.refined_track_id == SHOOTER_ID
    assert row.refined_correct is True
    assert replay.baseline_accuracy.denominator == 0
    assert replay.refined_known_accuracy.numerator == 1


def test_flag_on_record_without_a_single_frame_pick_scores_the_baseline_as_a_miss() -> None:
    record = _record(
        1, SHOOTER_ID, 11, frameEvidence=_evidence().to_dict(), singleFrameTrackId=None
    )

    row = _row(replay_actor_refinement(make_draft(), {1: record}, truth=make_truth()), 1)

    assert row.baseline_track_id is None
    assert row.baseline_correct is False  # the single-frame matcher found no actor
    assert row.refined_correct is True


def test_non_draft_input_is_rejected() -> None:
    with pytest.raises(ValueError):
        replay_actor_refinement({"events": "nope"}, {})


# --------------------------------------------------------------------------------- CLI


def _write_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    debug_dir = tmp_path / "debug"
    debug_dir.mkdir()
    for index, record in make_records().items():
        (debug_dir / f"event_{index:03d}_pass2.json").write_text(json.dumps(record), "utf-8")
    draft = tmp_path / "draft.json"
    draft.write_text(json.dumps(make_draft()), "utf-8")
    labels = tmp_path / "labels.json"
    labels.write_text(make_truth().model_dump_json(by_alias=True), "utf-8")
    return draft, debug_dir, labels


def _args(draft: Path, debug_dir: Path, labels: Path, *extra: str) -> list[str]:
    return [
        COMMAND,
        "--draft",
        str(draft),
        "--debug-dir",
        str(debug_dir),
        "--labels",
        str(labels),
        *extra,
    ]


def test_cli_writes_the_summary_and_warns_when_incomplete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, debug_dir, labels = _write_inputs(tmp_path)
    out = tmp_path / "summary.json"

    status = cli_main(_args(draft, debug_dir, labels, "--json-out", str(out)))

    assert status == 0
    summary = json.loads(out.read_text("utf-8"))
    assert summary["pickChangedEventIndices"] == [1]
    captured = capsys.readouterr()
    assert "Baseline top-1 (all records): 66.7% (2/3)" in captured.out
    assert "e03 Goal 300.0s -> NO_FRAME_EVIDENCE" in captured.out
    assert "the replay is incomplete" in captured.err


def test_cli_is_idempotent(tmp_path: Path) -> None:
    draft, debug_dir, labels = _write_inputs(tmp_path)
    first, second = tmp_path / "first.json", tmp_path / "second.json"

    assert cli_main(_args(draft, debug_dir, labels, "--json-out", str(first))) == 0
    assert cli_main(_args(draft, debug_dir, labels, "--json-out", str(second))) == 0

    assert first.read_bytes() == second.read_bytes()


@pytest.mark.parametrize("target", ["draft", "labels", "record"])
def test_cli_never_overwrites_a_consumed_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], target: str
) -> None:
    draft, debug_dir, labels = _write_inputs(tmp_path)
    paths = {"draft": draft, "labels": labels, "record": debug_dir / "event_001_pass2.json"}
    before = paths[target].read_bytes()

    status = cli_main(_args(draft, debug_dir, labels, "--json-out", str(paths[target])))

    assert status == 2
    assert paths[target].read_bytes() == before
    assert "must not overwrite" in capsys.readouterr().err


def test_cli_never_overwrites_a_record_through_a_hard_link(tmp_path: Path) -> None:
    draft, debug_dir, labels = _write_inputs(tmp_path)
    record = debug_dir / "event_002_pass2.json"
    before = record.read_bytes()
    link = tmp_path / "linked.json"
    os.link(record, link)

    status = cli_main(_args(draft, debug_dir, labels, "--json-out", str(link)))

    assert status == 2
    assert record.read_bytes() == before


def test_cli_never_overwrites_a_record_through_a_symlink(tmp_path: Path) -> None:
    draft, debug_dir, labels = _write_inputs(tmp_path)
    record = debug_dir / "event_001_pass2.json"
    before = record.read_bytes()
    link = tmp_path / "symlinked.json"
    try:
        link.symlink_to(record)
    except OSError:
        pytest.skip("symlinks are not permitted on this system")

    status = cli_main(_args(draft, debug_dir, labels, "--json-out", str(link)))

    assert status == 2
    assert record.read_bytes() == before


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--tolerance-sec", "-1"], "--tolerance-sec must be a non-negative number"),
        (["--tolerance-sec", "nan"], "--tolerance-sec must be a non-negative number"),
    ],
)
def test_cli_rejects_invalid_arguments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str], message: str
) -> None:
    draft, debug_dir, labels = _write_inputs(tmp_path)

    status = cli_main(_args(draft, debug_dir, labels, *extra))

    assert status == 2
    assert message in capsys.readouterr().err


def test_cli_reports_a_missing_debug_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, _, labels = _write_inputs(tmp_path)

    status = cli_main(_args(draft, tmp_path / "absent", labels))

    assert status == 2
    assert "debug directory not found" in capsys.readouterr().err


def test_cli_reports_a_missing_draft(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, debug_dir, labels = _write_inputs(tmp_path)

    status = cli_main(_args(tmp_path / "absent.json", debug_dir, labels))

    assert status == 2
    assert "input file not found" in capsys.readouterr().err


# ------------------------------------------------------------------- ball filter (#204)

CONE_X, CONE_Y = 360.0, 20.0
PAN_PX = 30.0
STATIC = static_ball_filter(DEFAULT_BALL_FILTER_SPEC)


def _cone_samples(*, pan: bool = False) -> tuple[BoxSample, ...]:
    """A cone on the deck through the whole window; ``pan`` moves it with a camera pan."""
    samples = []
    for step, time_sec in enumerate(_times(EVENT_TIME - 2.5, EVENT_TIME + 2.5)):
        x = CONE_X - (PAN_PX * step if pan else 0.0)
        samples.append(_sample(time_sec, (x, CONE_Y, x + 8.0, CONE_Y + 8.0)))
    return tuple(samples)


def _moving_ball() -> tuple[BoxSample, ...]:
    times = _times(EVENT_TIME - 2.5, EVENT_TIME + 2.5)
    return tuple(
        _sample(t, (40.0 + 12.0 * step, 200.0, 48.0 + 12.0 * step, 208.0))
        for step, t in enumerate(times)
    )


def _with_cone(evidence: FrameEvidence) -> FrameEvidence:
    ball = tuple(sorted(evidence.ball + _cone_samples(), key=lambda s: s.frame_index))
    return FrameEvidence(
        evidence.hint, evidence.frame_width, evidence.frame_height, evidence.tracks, ball
    )


def test_static_ball_filter_removes_the_cone_and_keeps_the_moving_ball() -> None:
    evidence = _evidence(ball=_moving_ball() + _cone_samples())

    filtered, removal = STATIC(evidence)

    assert filtered.ball == _moving_ball()
    assert removal.total == len(evidence.ball)
    assert removal.removed == _cone_samples()
    assert removal.render() == f"removed 21/42 ball samples: 21x({CONE_X + 4:.0f},{CONE_Y + 4:.0f})"


def test_static_ball_filter_compensates_camera_motion_with_v2_warps() -> None:
    cone = _cone_samples(pan=True)
    warps = tuple(
        FrameWarp(s.frame_index, s.video_time_sec, (1.0, 0.0, -PAN_PX, 0.0, 1.0, 0.0)) for s in cone
    )
    scene = SceneEvidence(tuple(CandidateSample(s, None) for s in cone), warps)
    v1 = _evidence(ball=cone)

    assert STATIC(v1)[1].removed == ()
    assert STATIC(replace(v1, scene=scene))[1].removed == cone


def test_static_ball_filter_also_removes_a_motionless_held_ball() -> None:
    """Known limitation: a ball held perfectly still for seconds looks like clutter."""
    _, removal = STATIC(_evidence(ball=_ball_path()))

    assert {s.video_time_sec for s in removal.removed} == set(
        _times(EVENT_TIME - 2.5, RELEASE_TIME)
    )


def test_ball_filter_comparison_reports_removals_and_metrics_before_and_after() -> None:
    records = make_records()
    records[1]["frameEvidence"] = _with_cone(_evidence(ball=_moving_ball())).to_dict()

    comparison = compare_ball_filter(
        make_draft(), records, mode=BALL_FILTER_STATIC, ball_filter=STATIC, truth=make_truth()
    )

    assert all(row.ball_removal is None for row in comparison.before.rows)
    assert [row.event_index for row in comparison.after.removal_rows] == [1]
    assert comparison.removed_samples == len(_cone_samples())
    summary = comparison.to_dict()
    assert summary["ballFilter"] == BALL_FILTER_STATIC
    assert summary["removalEventIndices"] == [1]
    assert "rows" not in summary["before"]
    assert summary["after"]["rows"][0]["ballFilter"]["removedSamples"] == len(_cone_samples())
    lines = comparison.render_lines()
    assert lines[0].startswith("Ball filter 'static' (#204, removal only): 21 ball sample(s)")
    assert any(line.startswith("    e01 Shot on Goal: removed 21/42") for line in lines)
    assert any("Mean event-time error (refined):" in line for line in lines)


def test_ball_filter_never_moves_a_clean_release() -> None:
    """With the cone removed the release is the same as on the clean evidence."""
    clean = replay_actor_refinement(
        make_draft(),
        {1: _record(1, NEIGHBOUR_ID, 2, frameEvidence=_evidence(ball=_moving_ball()).to_dict())},
    )
    filtered = replay_actor_refinement(
        make_draft(),
        {
            1: _record(
                1,
                NEIGHBOUR_ID,
                2,
                frameEvidence=_with_cone(_evidence(ball=_moving_ball())).to_dict(),
            )
        },
        ball_filter=STATIC,
    )

    assert filtered.rows[0].refined == clean.rows[0].refined


def test_cli_ball_filter_writes_the_before_and_after_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, debug_dir, labels = _write_inputs(tmp_path)
    record = make_records()[1]
    record["frameEvidence"] = _with_cone(_evidence(ball=_moving_ball())).to_dict()
    (debug_dir / "event_001_pass2.json").write_text(json.dumps(record), "utf-8")
    out = tmp_path / "summary.json"

    status = cli_main(
        _args(draft, debug_dir, labels, "--ball-filter", "static", "--json-out", str(out))
    )

    assert status == 0
    summary = json.loads(out.read_text("utf-8"))
    assert summary["ballFilter"] == "static"
    assert summary["removedSamples"] == len(_cone_samples())
    assert set(summary["before"]) == set(summary["after"]) - {"rows"}
    captured = capsys.readouterr()
    assert "e01 Shot on Goal: removed 21/42 ball samples" in captured.out
    assert "#183 metrics before -> after the ball filter:" in captured.out
    assert "the replay is incomplete" in captured.err


def test_cli_rejects_an_unknown_ball_filter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, debug_dir, labels = _write_inputs(tmp_path)
    args = _args(draft, debug_dir, labels, "--ball-filter", "magic")

    with pytest.raises(SystemExit) as exc:
        cli_main(args)

    assert exc.value.code == 2
    assert "invalid choice: 'magic'" in capsys.readouterr().err


# ------------------------------------------------------------------ role windows (#205)


def _early_release_record() -> dict[str, Any]:
    """A pre-#205 shot block whose ball is released 3 s before the Pass 1 time."""
    early_release = EVENT_TIME - 3.0
    evidence = _evidence(ball=_ball_path(early_release, start=EVENT_TIME - 4.0))
    return _record(1, NEIGHBOUR_ID, 2, frameEvidence=evidence.to_dict())


def test_profile_gives_pre_205_blocks_the_role_window_of_their_definition() -> None:
    draft, records = make_draft(), {1: _early_release_record()}

    symmetric = _row(replay_actor_refinement(draft, records), 1)
    role = _row(replay_actor_refinement(draft, records, profile=WaterPoloProfile()), 1)

    assert symmetric.refined is not None
    assert role.refined is not None
    assert symmetric.refined.time.window == DEFAULT_SEARCH_WINDOW
    assert symmetric.refined.time.source == TIME_SOURCE_PASS1
    assert role.refined.time.window == Pass2Window(4.0, 1.5)
    assert role.refined.time.source == TIME_SOURCE_BALL_RELEASE
    assert role.refined.time.refined_time_sec == pytest.approx(EVENT_TIME - 3.0)


def test_non_shot_events_keep_the_default_window_under_a_profile() -> None:
    evidence = _evidence(_hint(is_shot=False, is_ball_action=True))

    windowed = with_role_window(evidence, _event(STEAL, EVENT_TIME), WaterPoloProfile())

    assert windowed.hint.window == DEFAULT_SEARCH_WINDOW


def test_role_window_copy_keeps_every_other_field() -> None:
    evidence = replace(_evidence(), anchor=_PASS1_TIME)

    windowed = with_role_window(evidence, _event(SHOT, EVENT_TIME), WaterPoloProfile())

    assert windowed.hint == replace(evidence.hint, window=Pass2Window(4.0, 1.5))
    assert replace(windowed, hint=evidence.hint) == evidence


def test_a_persisted_window_wins_over_the_profile() -> None:
    persisted = Pass2Window(1.0, 1.0)
    evidence = _evidence(_hint(window=persisted))

    windowed = with_role_window(evidence, _event(SHOT, EVENT_TIME), WaterPoloProfile())

    assert windowed.hint.window == persisted


def test_cli_replays_with_the_role_windows(tmp_path: Path) -> None:
    draft_path = tmp_path / "draft.json"
    draft_path.write_text(json.dumps(make_draft()), encoding="utf-8")
    debug_dir = tmp_path / "debug"
    debug_dir.mkdir()
    (debug_dir / "event_001_pass2.json").write_text(
        json.dumps(_early_release_record()), encoding="utf-8"
    )
    out = tmp_path / "replay.json"

    code = cli_main(
        [COMMAND, "--draft", str(draft_path), "--debug-dir", str(debug_dir), "--json-out", str(out)]
    )

    assert code == 0
    refined = json.loads(out.read_text(encoding="utf-8"))["rows"][0]["refinedMatch"]
    assert refined["timeSource"] == TIME_SOURCE_BALL_RELEASE
    assert (refined["searchBeforeSec"], refined["searchAfterSec"]) == (4.0, 1.5)
