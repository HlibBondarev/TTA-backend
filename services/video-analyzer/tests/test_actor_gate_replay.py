"""Exact offline replay of the #179 auto-confirm gates on the v3 Pass 2 debug records."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from video_analyzer.cli import main as cli_main
from video_analyzer.eval.actor_gate_replay import (
    ActorGateReplay,
    gated_draft,
    load_pass2_records,
    replay_actor_gates,
)
from video_analyzer.eval.orientation_replay import hinted_orientation
from video_analyzer.eval.schema import FullMatchGroundTruth
from video_analyzer.pass1.models import UNVERIFIED_REASON
from video_analyzer.pass2.auto_confirm_gates import SIMULATED_MIN_ACTOR_MARGIN
from video_analyzer.pass2.failure_reasons import (
    REVIEW_CONFLICTING_EVENT_NEARBY,
    REVIEW_GOAL_SIDE_INCONSISTENT,
    REVIEW_LOW_ACTOR_MARGIN,
    REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS,
    REVIEW_SHOT_ACTOR_AMBIGUOUS,
)
from video_analyzer.sport.profile import WaterPoloProfile

PROFILE = WaterPoloProfile()
ID_PREFIX = "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f"
COMMAND = "replay-actor-gates"

# Definition suffix -> (name, isPositive, isShot), as in the system snapshot.
DEFINITIONS: dict[str, tuple[str, bool, bool]] = {
    "51": ("Steal", True, False),
    "53": ("Dribble Advance", True, False),
    "54": ("Shot on Goal", True, True),
    "57": ("Goal", True, True),
    "62": ("Sprint Won", True, False),
    "64": ("Turnover", False, False),
    "70": ("Missed Shot", False, True),
    "72": ("Goal", False, True),
}

# All 65 v3 Pass 2 event times, in event-index order (event i is index i - 1).
V3_TIMES: tuple[float, ...] = (
    18.5, 38.5, 60.5, 76.0, 100.5, 122.0, 174.0, 210.0, 229.0, 371.5, 419.5, 472.0, 493.0,
    511.0, 640.5, 655.0, 694.0, 745.0, 745.0, 802.0, 868.0, 882.0, 901.0, 931.0, 1011.0,
    1043.0, 1059.5, 1118.0, 1142.0, 1193.0, 1214.0, 1309.5, 1318.0, 1337.0, 1445.0, 1485.0,
    1514.5, 1541.0, 1560.0, 1587.0, 1587.5, 1600.5, 1631.0, 1660.0, 1708.5, 1756.5, 1777.0,
    1806.0, 1824.5, 1873.5, 1905.0, 1931.5, 1972.0, 1989.5, 2031.5, 2063.5, 2082.0, 2166.5,
    2188.5, 2248.0, 2268.0, 568.0, 583.0, 643.0, 2333.5,
)  # fmt: skip

# The 13 v3 auto-confirms: (index, definition, zone, period, cap, matchScore, top scores).
V3_AUTO_CONFIRMS: tuple[tuple[int, str, str, int, int, float, tuple[float, ...]], ...] = (
    (2, "54", "right_attack_zone", 1, 3, 0.4769, (0.4769, 0.3403, 0.3396)),
    (8, "70", "opponent_goal_area", 1, 12, 0.3658, (0.3658,)),
    (14, "54", "opponent_goal_area", 1, 4, 0.7146, (0.7146, 0.4705, 0.2759)),
    (19, "57", "left_goal", 1, 4, 0.4997, (0.4997, 0.4748, 0.4125)),
    (20, "57", "left_goal", 1, 7, 0.5814, (0.5814, 0.4258, 0.3674)),
    (22, "64", "right_attack", 1, 7, 0.4181, (0.4181, 0.3851, 0.3788)),
    (26, "53", "center", 1, 2, 0.4363, (0.4363, 0.3176, 0.2855)),
    (30, "54", "right_goal", 1, 4, 0.3953, (0.3953, 0.3417)),
    (32, "51", "center", 1, 12, 0.5261, (0.5261, 0.39, 0.3441)),
    (40, "54", "right_goal", 1, 12, 0.4719, (0.4719, 0.3445, 0.304)),
    (59, "54", "right_attack_zone", 1, 10, 0.4033, (0.4033, 0.3759, 0.3627)),
    (62, "62", "center", 2, 12, 0.3745, (0.3745, 0.3557, 0.3153)),
    (63, "54", "right_attack", 2, 2, 0.6465, (0.6465, 0.3137)),
)
# Events already in review in v3 (wrong cap or no tracklet): index -> definition suffix.
V3_REVIEW_DEFINITIONS = {17: "57", 18: "72", 41: "54", 45: "57"}
# Coach labels near the auto-confirms with the same definition: (time, definition, cap).
V3_LABELS: tuple[tuple[float, str, int], ...] = (
    (38.5, "54", 14),
    (514.0, "54", 11),
    (882.0, "64", 6),
    (1043.0, "53", 2),
    (1305.5, "51", 12),
    (568.0, "62", 12),
    (583.0, "54", 11),
)
DEFAULT_KEPT = [22, 26, 32, 62]
MARGIN_KEPT = [26, 32]
CORRECT = {26, 32, 62}


def _event(index: int, suffix: str, *, zone: str = "center", period: int = 1) -> dict[str, Any]:
    name, is_positive, is_shot = DEFINITIONS[suffix]
    return {
        "eventDefinitionId": ID_PREFIX + suffix,
        "promptCode": f"EVT_{suffix}",
        "eventName": name,
        "isPositive": is_positive,
        "isShot": is_shot,
        "periodNumber": period,
        "videoTimeSec": V3_TIMES[index - 1],
        "poolZoneHint": zone,
        "matchLineupId": None,
        "resolvedCapNumber": None,
        "needsReview": True,
        "reviewReasons": ["NO_PLAYER_TRACKLET_MATCHED"],
    }


def v3_draft() -> dict[str, Any]:
    events = [_event(index, V3_REVIEW_DEFINITIONS.get(index, "51")) for index in range(1, 66)]
    for index, suffix, zone, period, cap, _, _ in V3_AUTO_CONFIRMS:
        event = _event(index, suffix, zone=zone, period=period)
        event.update(
            matchLineupId=str(uuid4()), resolvedCapNumber=cap, needsReview=False, reviewReasons=[]
        )
        events[index - 1] = event
    return {"events": events, "timeAnchors": []}


def v3_records() -> dict[int, dict[str, Any]]:
    return {
        index: {
            "eventIndex": index,
            "matchedTracklet": {"trackId": 1, "matchScore": score, "teamClass": "tracked"},
            "candidates": [{"trackId": i, "finalScore": s} for i, s in enumerate(scores, 1)]
            + [{"trackId": 99, "finalScore": None}],
        }
        for index, _, _, _, _, score, scores in V3_AUTO_CONFIRMS
    }


def v3_truth() -> FullMatchGroundTruth:
    return FullMatchGroundTruth.model_validate(
        {
            "schemaVersion": "1.0-ground-truth",
            "periods": [
                {
                    "periodNumber": 1,
                    "whistleStartSec": 9.0,
                    "clockStartFirstTouchSec": 16.0,
                    "periodEndSec": 543.0,
                    "trackedDefendedGoalSide": "left",
                }
            ],
            "groundTruthEvents": [
                {
                    "source": f"label_{position}",
                    "videoTimeSec": time_sec,
                    "eventDefinitionId": ID_PREFIX + suffix,
                    "capNumber": cap,
                }
                for position, (time_sec, suffix, cap) in enumerate(V3_LABELS)
            ],
        }
    )


def _replay(min_actor_margin: float | None = None, oriented: bool = True) -> ActorGateReplay:
    return replay_actor_gates(
        v3_draft(),
        v3_records(),
        PROFILE,
        orientation=hinted_orientation(PROFILE, "left") if oriented else None,
        min_actor_margin=min_actor_margin,
        truth=v3_truth(),
    )


def _row(replay: ActorGateReplay, index: int):
    return next(row for row in replay.rows if row.event_index == index)


# ------------------------------------------------------------------ v3 exact replay


def test_v3_baseline_has_13_auto_confirms_at_3_of_13_precision() -> None:
    replay = _replay()

    assert len(replay.rows) == 13
    assert replay.precision_before.numerator == 3
    assert replay.precision_before.denominator == 13
    assert {row.event_index for row in replay.rows if row.correct} == CORRECT


def test_v3_default_gates_keep_4_auto_confirms_at_3_of_4_precision() -> None:
    replay = _replay()

    assert [row.event_index for row in replay.kept_rows] == DEFAULT_KEPT
    assert replay.precision_after.numerator == 3
    assert replay.precision_after.denominator == 4
    assert replay.lost_correct == []


def test_v3_default_gates_block_every_shot_class_auto_confirm() -> None:
    replay = _replay()

    for row in replay.rows:
        expected = DEFINITIONS[_suffix(row.event_index)][2]
        assert (REVIEW_SHOT_ACTOR_AMBIGUOUS in row.blocked_by) is expected


def test_v3_conflict_gate_catches_both_twins() -> None:
    replay = _replay()

    assert REVIEW_CONFLICTING_EVENT_NEARBY in _row(replay, 19).blocked_by  # e18 at 745.0
    assert REVIEW_CONFLICTING_EVENT_NEARBY in _row(replay, 40).blocked_by  # e41 at 1587.5
    others = [row for row in replay.rows if row.event_index not in (19, 40)]
    assert all(REVIEW_CONFLICTING_EVENT_NEARBY not in row.blocked_by for row in others)


def test_v3_side_gate_flags_goals_at_the_defended_goal() -> None:
    replay = _replay()

    flagged = [
        row.event_index for row in replay.rows if REVIEW_GOAL_SIDE_INCONSISTENT in row.blocked_by
    ]
    assert flagged == [19, 20]


def test_v3_conflict_and_side_gates_are_subsets_of_the_shot_gate() -> None:
    replay = _replay()

    for row in replay.rows:
        if {REVIEW_CONFLICTING_EVENT_NEARBY, REVIEW_GOAL_SIDE_INCONSISTENT} & set(row.blocked_by):
            assert REVIEW_SHOT_ACTOR_AMBIGUOUS in row.blocked_by


def test_v3_without_orientation_keeps_the_same_auto_confirms() -> None:
    replay = _replay(oriented=False)

    assert [row.event_index for row in replay.kept_rows] == DEFAULT_KEPT
    assert all(REVIEW_GOAL_SIDE_INCONSISTENT not in row.blocked_by for row in replay.rows)


def test_v3_margin_gate_reaches_2_of_2_and_loses_e62() -> None:
    replay = _replay(SIMULATED_MIN_ACTOR_MARGIN)

    assert [row.event_index for row in replay.kept_rows] == MARGIN_KEPT
    assert replay.precision_after.numerator == 2
    assert replay.precision_after.denominator == 2
    assert [row.event_index for row in replay.lost_correct] == [62]
    assert _row(replay, 62).blocked_by == (REVIEW_LOW_ACTOR_MARGIN,)
    assert _row(replay, 22).blocked_by == (REVIEW_LOW_ACTOR_MARGIN,)


def test_v3_review_events_e17_and_e45_stay_in_review() -> None:
    replay = _replay(SIMULATED_MIN_ACTOR_MARGIN)

    replayed = {row.event_index for row in replay.rows}
    assert 17 not in replayed
    assert 45 not in replayed


def test_v3_single_scored_tracklet_has_no_margin() -> None:
    assert _row(_replay(), 8).runner_up_margin is None


def test_replay_summary_is_json_serializable() -> None:
    summary = _replay().to_dict()

    assert json.loads(json.dumps(summary, allow_nan=False)) == summary
    assert summary["autoConfirmsBefore"] == 13
    assert summary["autoConfirmsAfter"] == 4
    assert summary["keptEventIndices"] == DEFAULT_KEPT


def test_replay_without_truth_is_unscored() -> None:
    replay = replay_actor_gates(v3_draft(), v3_records(), PROFILE)

    assert replay.scored is False
    assert all(row.correct is None for row in replay.rows)
    assert replay.to_dict()["precisionAfter"] is None


def test_replay_leaves_the_draft_unchanged() -> None:
    draft = v3_draft()
    before = json.dumps(draft, sort_keys=True)

    replay_actor_gates(
        draft, v3_records(), PROFILE, orientation=hinted_orientation(PROFILE, "left")
    )

    assert json.dumps(draft, sort_keys=True) == before


def test_gated_draft_sends_blocked_auto_confirms_to_review() -> None:
    draft = v3_draft()

    gated = gated_draft(draft, _replay())

    confirmed = [
        index
        for index, item in enumerate(gated["events"], 1)
        if item["matchLineupId"] is not None and not item["needsReview"]
    ]
    assert confirmed == DEFAULT_KEPT
    blocked = gated["events"][18]  # e19
    assert blocked["resolvedCapNumber"] is None
    assert blocked["needsReview"] is True
    assert blocked["reviewReasons"] == [
        REVIEW_SHOT_ACTOR_AMBIGUOUS,
        REVIEW_CONFLICTING_EVENT_NEARBY,
        REVIEW_GOAL_SIDE_INCONSISTENT,
    ]
    assert draft["events"][18]["needsReview"] is False


def test_gated_draft_keeps_existing_review_reasons_once() -> None:
    draft = v3_draft()
    draft["events"][1]["reviewReasons"] = [REVIEW_SHOT_ACTOR_AMBIGUOUS]

    gated = gated_draft(draft, _replay())

    assert gated["events"][1]["reviewReasons"] == [REVIEW_SHOT_ACTOR_AMBIGUOUS]


def test_missing_record_is_reported_as_not_evaluated() -> None:
    records = v3_records()
    del records[62]

    replay = replay_actor_gates(
        v3_draft(), records, PROFILE, min_actor_margin=SIMULATED_MIN_ACTOR_MARGIN, truth=v3_truth()
    )

    row = _row(replay, 62)
    assert row.record_missing is True
    assert row.kept is False
    assert row.blocked_by == ()
    assert replay.complete is False
    assert [r.event_index for r in replay.missing_record_rows] == [62]
    assert [r.event_index for r in replay.kept_rows] == MARGIN_KEPT
    assert replay.lost_correct == []
    assert replay.to_dict()["missingRecordEventIndices"] == [62]


def test_gated_draft_leaves_an_unevaluated_auto_confirm_unchanged() -> None:
    records = v3_records()
    del records[62]
    draft = v3_draft()

    gated = gated_draft(draft, replay_actor_gates(draft, records, PROFILE))

    assert gated["events"][61] == draft["events"][61]


def test_record_without_a_matched_tracklet_is_evaluated_without_actor_evidence() -> None:
    records = v3_records()
    records[62] = {"eventIndex": 62, "matchedTracklet": None, "candidates": []}

    replay = replay_actor_gates(
        v3_draft(), records, PROFILE, min_actor_margin=SIMULATED_MIN_ACTOR_MARGIN
    )

    row = _row(replay, 62)
    assert row.record_missing is False
    assert row.runner_up_margin is None
    assert row.kept is True
    assert replay.complete is True


def test_complete_v3_replay_has_no_missing_records() -> None:
    replay = _replay()

    assert replay.complete is True
    assert replay.to_dict()["missingRecordEventIndices"] == []


def test_unverified_neighbour_does_not_send_an_event_to_review() -> None:
    draft = v3_draft()
    draft["events"][17]["reviewReasons"].append(UNVERIFIED_REASON)  # e18, twin of e19

    replay = replay_actor_gates(draft, v3_records(), PROFILE)

    assert REVIEW_CONFLICTING_EVENT_NEARBY not in _row(replay, 19).blocked_by


def test_replay_rejects_a_non_draft_payload() -> None:
    with pytest.raises(ValueError, match="events"):
        replay_actor_gates({"events": "nope"}, {}, PROFILE)


def _suffix(index: int) -> str:
    return next(row[1] for row in V3_AUTO_CONFIRMS if row[0] == index)


# ------------------------------------------------------------------ v5 sprints (#235)


def _v5_sprint(suffix: str, name: str, is_positive: bool, time_sec: float, cap: int) -> dict:
    lineup_id = str(uuid4())
    return {
        "eventDefinitionId": ID_PREFIX + suffix,
        "promptCode": f"EVT_{suffix}",
        "eventName": name,
        "isPositive": is_positive,
        "isShot": False,
        "periodNumber": 2,
        "videoTimeSec": time_sec,
        "poolZoneHint": "center",
        "matchLineupId": lineup_id,
        "resolvedCapNumber": cap,
        "capConfidence": 0.95,
        "candidateLineupIds": [{"matchLineupId": lineup_id, "capNumber": cap, "score": 0.95}],
        "needsReview": False,
        "reviewReasons": [],
    }


def _v5_record(index: int) -> dict[str, Any]:
    return {
        "eventIndex": index,
        "matchedTracklet": {
            "trackId": 1,
            "matchScore": 0.5,
            "teamClass": "tracked",
            "ballEvidence": {"present": False},
        },
        "candidates": [{"trackId": 1, "finalScore": 0.5, "ballBonus": 0.0}],
    }


def test_v5_sprint_lost_is_blocked_and_sprint_won_is_kept_without_ball_evidence() -> None:
    # The actor of both sprints was never near the ball; only the event type separates them.
    draft = {
        "events": [
            _v5_sprint("62", "Sprint Won", True, 568.0, 12),
            _v5_sprint("78", "Sprint Lost", False, 1174.0, 10),
        ],
        "timeAnchors": [],
    }

    replay = replay_actor_gates(draft, {1: _v5_record(1), 2: _v5_record(2)}, PROFILE)
    gated = gated_draft(draft, replay)

    assert [row.event_index for row in replay.kept_rows] == [1]
    assert _row(replay, 2).blocked_by == (REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS,)
    assert gated["events"][0] == draft["events"][0]
    assert gated["events"][1] == {
        **draft["events"][1],
        "matchLineupId": None,
        "resolvedCapNumber": None,
        "needsReview": True,
        "reviewReasons": [REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS],
    }


# ------------------------------------------------------------------ records and CLI


def _write_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    debug_dir = tmp_path / "debug"
    debug_dir.mkdir()
    for index, record in v3_records().items():
        (debug_dir / f"event_{index:03d}_pass2.json").write_text(json.dumps(record), "utf-8")
    draft = tmp_path / "draft.json"
    draft.write_text(json.dumps(v3_draft()), "utf-8")
    labels = tmp_path / "labels.json"
    labels.write_text(v3_truth().model_dump_json(by_alias=True), "utf-8")
    return draft, debug_dir, labels


def test_load_pass2_records_keys_records_by_event_index(tmp_path: Path) -> None:
    _, debug_dir, _ = _write_inputs(tmp_path)

    records = load_pass2_records(debug_dir)

    assert sorted(records) == [row[0] for row in V3_AUTO_CONFIRMS]


def test_load_pass2_records_rejects_a_record_without_an_index(tmp_path: Path) -> None:
    (tmp_path / "event_001_pass2.json").write_text("{}", "utf-8")

    with pytest.raises(ValueError, match="eventIndex"):
        load_pass2_records(tmp_path)


def test_load_pass2_records_rejects_a_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not found"):
        load_pass2_records(tmp_path / "missing")


def test_cli_replays_the_gates_and_writes_the_summary(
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
            "--min-actor-margin",
            str(SIMULATED_MIN_ACTOR_MARGIN),
            "--json-out",
            str(summary_path),
            "--draft-out",
            str(tmp_path / "gated.json"),
        ]
    )

    assert status == 0
    gated = json.loads((tmp_path / "gated.json").read_text("utf-8"))
    assert sum(1 for item in gated["events"] if not item["needsReview"]) == len(MARGIN_KEPT)
    output = capsys.readouterr().out
    assert "Auto-confirms: 13 -> 2" in output
    assert "Correct auto-confirms lost: e62" in output
    summary = json.loads(summary_path.read_text("utf-8"))
    assert summary["keptEventIndices"] == MARGIN_KEPT
    assert summary["precisionAfter"] == 1.0


def test_cli_default_run_reports_3_of_4(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    draft, debug_dir, labels = _write_inputs(tmp_path)

    status = cli_main(
        [COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir), "--labels", str(labels)]
    )

    assert status == 0
    output = capsys.readouterr().out
    assert "Precision: 23.1% (3/13) -> 75.0% (3/4)" in output
    assert "Correct auto-confirms lost: none" in output


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--oracle-orientation"], "--oracle-orientation needs --labels"),
        (["--min-actor-margin", "2"], "--min-actor-margin must be between 0 and 1"),
        (["--tolerance-sec", "-1"], "--tolerance-sec must be a non-negative number"),
        (
            ["--draft-out", "same.json", "--json-out", "same.json"],
            "--draft-out and --json-out must be different files",
        ),
    ],
)
def test_cli_rejects_invalid_arguments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str], message: str
) -> None:
    draft, debug_dir, _ = _write_inputs(tmp_path)

    status = cli_main([COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir), *extra])

    assert status == 2
    assert message in capsys.readouterr().err


def test_cli_warns_when_a_pass2_record_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, debug_dir, _ = _write_inputs(tmp_path)
    (debug_dir / "event_062_pass2.json").unlink()

    status = cli_main([COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir)])

    assert status == 0
    captured = capsys.readouterr()
    assert "Not evaluated (Pass 2 record missing): e62" in captured.out
    assert "the replay is incomplete" in captured.err


@pytest.mark.parametrize("flag", ["--json-out", "--draft-out"])
def test_cli_never_overwrites_a_consumed_pass2_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    draft, debug_dir, _ = _write_inputs(tmp_path)
    record = debug_dir / "event_026_pass2.json"
    before = record.read_text("utf-8")

    status = cli_main(
        [COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir), flag, str(record)]
    )

    assert status == 2
    assert "must not overwrite" in capsys.readouterr().err
    assert record.read_text("utf-8") == before


def test_cli_reports_a_missing_debug_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, _, _ = _write_inputs(tmp_path)

    status = cli_main([COMMAND, "--draft", str(draft), "--debug-dir", str(tmp_path / "nope")])

    assert status == 2
    assert "cannot replay the actor gates" in capsys.readouterr().err
