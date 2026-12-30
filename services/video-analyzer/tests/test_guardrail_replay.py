"""Offline ``replay-guardrails`` (#207): shot direction and assist-scorer on persisted records."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from video_analyzer.cli import main as cli_main
from video_analyzer.eval.guardrail_replay import replay_guardrails
from video_analyzer.eval.orientation_replay import hinted_orientation
from video_analyzer.eval.schema import FullMatchGroundTruth
from video_analyzer.pass2.refined_matching import (
    TIME_SOURCE_BALL_RELEASE,
    BoxSample,
    EventHint,
    FrameEvidence,
    TimeRefinement,
    TrackEvidence,
)
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.sport.profile import Pass2Window, WaterPoloProfile

PROFILE = WaterPoloProfile()
COMMAND = "replay-guardrails"
ID_PREFIX = "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f"
ASSIST_ID, GOAL_ID, SHOT_ID, MISSED_ID = (ID_PREFIX + s for s in ("58", "57", "54", "70"))
SAVE_ID = ID_PREFIX + "55"
FRAME_W, FRAME_H = 1920, 1080
STEP_SEC = 0.25
WINDOW = Pass2Window(4.0, 1.5)
SCORER_BOX = (100.0, 100.0, 140.0, 180.0)
PASSER_BOX = (300.0, 100.0, 340.0, 180.0)
ASSIST_TIME, GOAL_TIME, SHOT_TIME, MISSED_TIME = 10.0, 12.0, 20.0, 30.0
SHARED_TIMES = tuple(11.0 + index * STEP_SEC for index in range(6))
RELEASE_TIME = 18.0
AWAY_STEP_PX = -300.0
"""Leftwards: away from the right goal period 1 attacks, at ~0.54 frame diagonals per second."""
SCORER_TRACK, ASSIST_TRACK, RUNNER_UP_TRACK = 2, 11, 1


def _event(definition_id: str, name: str, time_sec: float, **extra: Any) -> dict[str, Any]:
    return {
        "eventDefinitionId": definition_id,
        "eventName": name,
        "isPositive": definition_id != MISSED_ID,
        "isShot": definition_id in (GOAL_ID, SHOT_ID, MISSED_ID),
        "periodNumber": 1,
        "videoTimeSec": time_sec,
        "needsReview": True,
        "reviewReasons": [],
        **extra,
    }


def _draft() -> dict[str, Any]:
    return {
        "events": [
            _event(ASSIST_ID, "Assist", ASSIST_TIME, isLeadToGoal=True),
            _event(GOAL_ID, "Goal", GOAL_TIME),
            _event(SHOT_ID, "Shot on Goal", SHOT_TIME),
            _event(MISSED_ID, "Missed Shot", MISSED_TIME),
        ],
        "timeAnchors": [],
    }


def _track(track_id: int, box: tuple[float, float, float, float]) -> TrackEvidence:
    samples = tuple(BoxSample(round(t / STEP_SEC), t, box, 0.9) for t in SHARED_TIMES)
    return TrackEvidence(track_id, samples, TeamClass.TRACKED, tracked_share=1.0)


def _evidence(
    time_sec: float,
    *tracks: TrackEvidence,
    ball: tuple[BoxSample, ...] = (),
    anchor: TimeRefinement | None = None,
    is_shot: bool = False,
    target: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    hint = EventHint(time_sec, 0.9, target, is_shot, not is_shot, False, WINDOW)
    return FrameEvidence(hint, FRAME_W, FRAME_H, tracks, ball, anchor=anchor).to_dict()


def _candidate(track_id: int, score: float) -> dict[str, Any]:
    return {"trackId": track_id, "finalScore": score, "team": {"teamClass": "tracked"}}


def _shot_ball() -> tuple[BoxSample, ...]:
    samples = []
    for index in range(4):
        time_sec = RELEASE_TIME + 0.5 + index * STEP_SEC
        x = 1500.0 + index * AWAY_STEP_PX
        samples.append(BoxSample(round(time_sec / STEP_SEC), time_sec, (x, 500, x + 12, 512), 0.9))
    return tuple(samples)


def _records(goal_pick: int | None = SCORER_TRACK) -> dict[int, dict[str, Any]]:
    shot_anchor = TimeRefinement(SHOT_TIME, RELEASE_TIME, TIME_SOURCE_BALL_RELEASE, WINDOW)
    return {
        1: {
            "eventIndex": 1,
            "matchedTracklet": {"trackId": ASSIST_TRACK},
            "candidates": [_candidate(ASSIST_TRACK, 0.8), _candidate(RUNNER_UP_TRACK, 0.6)],
            "ocr": {"resolvedCapNumber": 9, "confidence": 0.3},
            "frameEvidence": _evidence(
                ASSIST_TIME, _track(ASSIST_TRACK, SCORER_BOX), _track(RUNNER_UP_TRACK, PASSER_BOX)
            ),
        },
        2: {
            "eventIndex": 2,
            "matchedTracklet": {"trackId": goal_pick} if goal_pick is not None else None,
            "candidates": [],
            "frameEvidence": _evidence(GOAL_TIME, _track(SCORER_TRACK, SCORER_BOX), is_shot=True),
        },
        3: {
            "eventIndex": 3,
            "matchedTracklet": None,
            "candidates": [],
            "frameEvidence": _evidence(
                SHOT_TIME, ball=_shot_ball(), anchor=shot_anchor, is_shot=True
            ),
        },
    }


def _truth(label_id: str = SHOT_ID) -> FullMatchGroundTruth:
    return FullMatchGroundTruth.model_validate(
        {
            "schemaVersion": "1.0-ground-truth",
            "periods": [
                {
                    "periodNumber": 1,
                    "whistleStartSec": 0.0,
                    "clockStartFirstTouchSec": 1.0,
                    "periodEndSec": 400.0,
                    "trackedDefendedGoalSide": "left",
                }
            ],
            "groundTruthEvents": [
                {"source": "label_0", "videoTimeSec": SHOT_TIME, "eventDefinitionId": label_id}
            ],
        }
    )


def _replay(**kwargs: Any):
    orientation = hinted_orientation(PROFILE, "left")
    return replay_guardrails(_draft(), _records(), PROFILE, orientation=orientation, **kwargs)


# ------------------------------------------------------------------ replay


def test_replay_flags_a_shot_flying_away_from_the_attacked_goal() -> None:
    replay = _replay(truth=_truth())

    assert [row.event_index for row in replay.shot_rows] == [2, 3, 4]
    assert [row.event_index for row in replay.flagged_shots] == [3]
    assert [row.event_index for row in replay.flagged_real_shots] == [3]


def test_replay_neither_judges_a_save_nor_takes_its_label_for_a_real_shot() -> None:
    draft = _draft()
    draft["events"].append(_event(SAVE_ID, "Save", SHOT_TIME) | {"isShot": True})

    replay = replay_guardrails(
        draft,
        _records(),
        PROFILE,
        orientation=hinted_orientation(PROFILE, "left"),
        truth=_truth(SAVE_ID),
    )

    assert [row.event_index for row in replay.shot_rows] == [2, 3, 4]
    assert [row.event_index for row in replay.flagged_shots] == [3]
    assert replay.flagged_real_shots == []


def test_replay_reports_a_shot_without_a_record_as_not_evaluated() -> None:
    missed = _replay().shot_rows[-1]

    assert missed.check is None
    assert missed.real_shot is None
    assert "not evaluated" in missed.render()


def test_replay_flags_an_assist_on_the_scorer_and_falls_back_to_the_runner_up() -> None:
    replay = _replay()

    row = replay.assist_rows[0]
    assert row.flagged
    assert row.goal_track_id == SCORER_TRACK
    assert row.decision is not None
    assert row.decision.final_track_id == RUNNER_UP_TRACK
    assert "SAME AS SCORER" in row.render()


def test_replay_refined_mode_keeps_the_recorded_pick_without_a_refined_one() -> None:
    replay = _replay(refined=True)

    assert replay.refined
    assert [row.event_index for row in replay.flagged_assists] == [1]


def test_replay_without_a_goal_pick_has_no_evidence_for_the_assist() -> None:
    orientation = hinted_orientation(PROFILE, "left")
    replay = replay_guardrails(_draft(), _records(goal_pick=None), PROFILE, orientation=orientation)

    row = replay.assist_rows[0]
    assert not row.flagged
    assert row.goal_track_id is None


def test_replay_without_the_goal_record_does_not_evaluate_the_assist() -> None:
    records = _records()
    del records[2]

    replay = replay_guardrails(_draft(), records, PROFILE)

    assert replay.assist_rows[0].decision is None
    assert "not evaluated" in replay.assist_rows[0].render()
    assert not replay.orientation_resolved


def test_replay_summary_lists_every_verdict() -> None:
    replay = _replay(truth=_truth())

    summary = replay.to_dict()
    lines = replay.render_lines()

    assert summary["flaggedShotEventIndices"] == [3]
    assert summary["flaggedRealShotEventIndices"] == [3]
    assert summary["flaggedAssistEventIndices"] == [1]
    assert summary["assists"][0]["finalTrackId"] == RUNNER_UP_TRACK
    assert "  Flagged labelled real shots: e03" in lines


# ------------------------------------------------------------------ CLI


def _write_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    debug_dir = tmp_path / "debug"
    debug_dir.mkdir()
    for index, record in _records().items():
        (debug_dir / f"event_{index:03d}_pass2.json").write_text(json.dumps(record), "utf-8")
    draft = tmp_path / "draft.json"
    draft.write_text(json.dumps(_draft()), "utf-8")
    labels = tmp_path / "labels.json"
    labels.write_text(_truth().model_dump_json(by_alias=True), "utf-8")
    return draft, debug_dir, labels


def test_cli_replays_the_guardrails_and_writes_the_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, debug_dir, labels = _write_inputs(tmp_path)
    summary_path = tmp_path / "summary.json"

    status = cli_main(
        [
            COMMAND,
            "--draft",
            str(draft),
            "--debug-dir",
            str(debug_dir),
            "--labels",
            str(labels),
            "--oracle-orientation",
            "--ball-filter",
            "static",
            "--json-out",
            str(summary_path),
        ]
    )

    assert status == 0
    output = capsys.readouterr().out
    assert "ASSIST_SAME_AS_SCORER: e01 flagged" in output
    summary = json.loads(summary_path.read_text("utf-8"))
    assert summary["orientationResolved"] is True
    assert summary["flaggedAssistEventIndices"] == [1]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--oracle-orientation"], "--oracle-orientation needs --labels"),
        (["--tolerance-sec", "-1"], "--tolerance-sec must be a non-negative number"),
        (["--min-cap-confidence", "2"], "--min-cap-confidence must be between 0 and 1"),
    ],
)
def test_cli_rejects_invalid_arguments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str], message: str
) -> None:
    draft, debug_dir, _ = _write_inputs(tmp_path)

    status = cli_main([COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir), *extra])

    assert status == 2
    assert message in capsys.readouterr().err


def test_cli_reports_a_malformed_draft(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    draft, debug_dir, _ = _write_inputs(tmp_path)
    draft.write_text(json.dumps({"events": "nope"}), "utf-8")

    status = cli_main([COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir)])

    assert status == 2
    assert "cannot replay the guardrails" in capsys.readouterr().err


# ------------------------------------------------------------------ review regressions


def _normalized(box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    return (box[0] / FRAME_W, box[1] / FRAME_H, box[2] / FRAME_W, box[3] / FRAME_H)


def test_replay_counts_a_labelled_shot_whose_definition_is_not_in_the_draft() -> None:
    draft = _draft()
    draft["events"] = [item for item in draft["events"] if item["eventDefinitionId"] != MISSED_ID]

    replay = replay_guardrails(
        draft,
        _records(),
        PROFILE,
        orientation=hinted_orientation(PROFILE, "left"),
        truth=_truth(label_id=MISSED_ID),
    )

    assert [row.event_index for row in replay.flagged_real_shots] == [3]


def test_refined_replay_drops_the_ocr_cap_of_a_tracklet_it_did_not_pick() -> None:
    records = _records()
    confident_cap = {"resolvedCapNumber": 14, "confidence": 0.95}
    records[1]["ocr"] = confident_cap
    # Inside the shared frames, so refinement has samples to move the pick to the passer box.
    records[1]["frameEvidence"] = _evidence(
        SHARED_TIMES[2],
        _track(ASSIST_TRACK, SCORER_BOX),
        _track(RUNNER_UP_TRACK, PASSER_BOX),
        target=_normalized(PASSER_BOX),
    )
    records[2]["ocr"] = confident_cap
    records[2]["frameEvidence"] = _evidence(
        GOAL_TIME, _track(SCORER_TRACK, SCORER_BOX), is_shot=True, target=_normalized(SCORER_BOX)
    )

    replay = replay_guardrails(_draft(), records, PROFILE, refined=True)

    decision = replay.assist_rows[0].decision
    assert decision is not None
    assert decision.original_track_id == RUNNER_UP_TRACK
    assert decision.check.basis == "BOX"
    assert not decision.flagged


def _ocr(**overrides: Any) -> dict[str, Any]:
    """A confident cap-14 reading of a white-capped (tracked) actor."""
    return {
        "resolvedCapNumber": 14,
        "confidence": 0.95,
        "observedCapColor": "white",
        "tileCapColors": [],
        "expectedCapColor": "white",
        "opponentCapColor": "blue",
        **overrides,
    }


@pytest.mark.parametrize(
    ("goal_ocr", "basis", "flagged"),
    [
        ({}, "CAP", True),
        ({"observedCapColor": "blue"}, "BOX", False),
        ({"observedCapColor": None, "tileCapColors": ["blue", "white"]}, "BOX", False),
    ],
)
def test_replay_ignores_a_cap_reading_the_color_guard_rejects(
    goal_ocr: dict[str, Any], basis: str, flagged: bool
) -> None:
    records = _records()
    records[1]["ocr"] = _ocr()
    records[2]["ocr"] = _ocr(**goal_ocr)
    # The goal's player is not the assist's: distinct boxes on the shared frames.
    records[2]["frameEvidence"] = _evidence(
        GOAL_TIME, _track(SCORER_TRACK, PASSER_BOX), is_shot=True
    )

    replay = replay_guardrails(_draft(), records, PROFILE)

    decision = replay.assist_rows[0].decision
    assert decision is not None
    assert decision.check.basis == basis
    assert decision.flagged is flagged


@pytest.mark.parametrize(
    ("single_frame", "pick", "basis"),
    [(RUNNER_UP_TRACK, RUNNER_UP_TRACK, "BOX"), (None, None, "NO_EVIDENCE")],
)
def test_refined_replay_restores_the_single_frame_pick_when_refinement_accepts_none(
    single_frame: int | None, pick: int | None, basis: str
) -> None:
    records = _records()
    # Recorded live with refinement on: refined final pick T11 (read as cap 14), single-frame
    # pick ``single_frame``. The assist evidence has no samples, so refinement accepts nothing.
    records[1]["singleFrameTrackId"] = single_frame
    records[1]["ocr"] = _ocr()
    records[2]["ocr"] = _ocr()

    replay = replay_guardrails(_draft(), records, PROFILE, refined=True)

    decision = replay.assist_rows[0].decision
    assert decision is not None
    assert decision.original_track_id == pick
    assert decision.check.basis == basis
    assert not decision.flagged
