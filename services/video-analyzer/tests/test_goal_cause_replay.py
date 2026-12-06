"""Offline ``replay-goal-causes`` scoring of goal back-tracking answers (#213)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from video_analyzer.cli import main
from video_analyzer.eval.goal_cause_replay import (
    DEFAULT_GOAL_CAUSE_TOLERANCE_SEC,
    lead_to_goal_labels,
    load_full_match_truth,
    load_goal_causes,
    replay_goal_causes,
)
from video_analyzer.sport import water_polo_ids as wp

JOB_ID = "7e43a49d-60ca-4c35-9524-13a52926a619"
BOX = [0.1, 0.2, 0.3, 0.4]


def _cause(
    item_id: int,
    goal_sec: float,
    status: str,
    definition: UUID | None = None,
    cause_sec: float | None = None,
    **extra: Any,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "itemId": item_id,
        "goalId": f"cand{item_id:03d}",
        "goalVideoTimeSec": goal_sec,
        "goalEventDefinitionId": str(wp.GOAL),
        "clipStartSec": goal_sec - 10.0,
        "clipEndSec": goal_sec + 1.0,
        "status": status,
        "causePromptCode": None if definition is None else f"CODE_{item_id}",
        "causeEventDefinitionId": None if definition is None else str(definition),
        "causeVideoTimeSec": cause_sec,
        "confidence": 0.8,
    }
    record.update(extra)
    return record


def _label(time_sec: float, definition: UUID, short_name: str, lead: bool = True):
    return {
        "source": f"label_{time_sec}",
        "videoTimeSec": time_sec,
        "eventDefinitionId": str(definition),
        "shortName": short_name,
        "isLeadToGoal": lead,
    }


CAUSES = [
    # Correct Assist with a box.
    _cause(1, 100.0, "created", wp.ASSIST, 98.0, actorBboxNormalized=BOX, actorTimeSec=97.5),
    # Wrong definition near a real label: a false created cause.
    _cause(2, 200.0, "created", wp.EXCLUSION, 195.0),
    # Confirmed Player Beaten 3 s from its label: counts for recall, not precision.
    _cause(3, 300.0, "confirmed", wp.PLAYER_BEATEN, 297.0),
    _cause(4, 400.0, "no_cause"),
    _cause(5, 500.0, "rejected", wp.ASSIST),
    _cause(6, 600.0, "low_confidence", wp.ASSIST, 598.0),
    _cause(7, 700.0, "missing"),
]
LABELS = [
    _label(98.5, wp.ASSIST, "A"),
    _label(195.0, wp.EXCLUSION_EARNED, "EE"),
    _label(300.0, wp.PLAYER_BEATEN, "PB"),
    _label(598.0, wp.ASSIST, "A"),
    _label(50.0, wp.STEAL, "SW", lead=False),
]


def _write_inputs(tmp_path: Path, causes=CAUSES, labels=LABELS) -> tuple[Path, Path]:
    debug_dir = tmp_path / "debug"
    (debug_dir / "verifier").mkdir(parents=True)
    artifact = {
        "artifactSchemaVersion": 1,
        "jobId": JOB_ID,
        "artifactType": "verifier_goal_causes",
        "goalCauses": causes,
    }
    (debug_dir / "verifier" / "goal_causes.json").write_text(json.dumps(artifact), "utf-8")
    labels_path = tmp_path / "truth.json"
    truth = {"schemaVersion": "1.0-ground-truth", "groundTruthEvents": labels}
    labels_path.write_text(json.dumps(truth), "utf-8")
    return debug_dir, labels_path


def _replay(tmp_path: Path, tolerance: float = DEFAULT_GOAL_CAUSE_TOLERANCE_SEC):
    debug_dir, labels_path = _write_inputs(tmp_path)
    return replay_goal_causes(
        load_goal_causes(debug_dir), load_full_match_truth(labels_path), tolerance
    )


def test_status_counts_cover_every_status(tmp_path: Path) -> None:
    replay = _replay(tmp_path)

    assert replay.status_counts == {
        "created": 2,
        "confirmed": 1,
        "no_cause": 1,
        "rejected": 1,
        "low_confidence": 1,
        "missing": 1,
    }


def test_precision_is_over_created_causes_with_an_exact_definition(tmp_path: Path) -> None:
    payload = _replay(tmp_path).to_dict()

    assert payload["goals"] == 7
    assert payload["createdPrecision"] == {"count": 1, "total": 2, "ratio": pytest.approx(0.5)}


def test_recall_counts_created_and_confirmed_causes(tmp_path: Path) -> None:
    payload = _replay(tmp_path).to_dict()

    assert payload["leadToGoalRecall"] == {"count": 2, "total": 4, "ratio": pytest.approx(0.5)}
    assert payload["assistRecall"] == {"count": 1, "total": 2, "ratio": pytest.approx(0.5)}
    missed = {(item["shortName"], item["videoTimeSec"]) for item in payload["missedLabels"]}
    assert missed == {("EE", 195.0), ("A", 598.0)}


def test_box_coverage_counts_created_causes_with_a_box(tmp_path: Path) -> None:
    payload = _replay(tmp_path).to_dict()

    assert payload["createdWithActorBox"] == {"count": 1, "total": 2, "ratio": pytest.approx(0.5)}


def test_tolerance_limits_the_matches(tmp_path: Path) -> None:
    payload = _replay(tmp_path, tolerance=0.25).to_dict()

    assert payload["createdPrecision"]["count"] == 0
    assert payload["leadToGoalRecall"]["count"] == 0


def test_each_label_is_matched_once_nearest_first(tmp_path: Path) -> None:
    causes = [
        _cause(1, 100.0, "created", wp.ASSIST, 96.0),
        _cause(2, 101.0, "created", wp.ASSIST, 98.0),
    ]
    debug_dir, labels_path = _write_inputs(tmp_path, causes, [_label(98.5, wp.ASSIST, "A")])

    replay = replay_goal_causes(load_goal_causes(debug_dir), load_full_match_truth(labels_path))

    matched = [row.matched is not None for row in replay.rows]
    assert matched == [False, True]


def test_per_goal_rows_are_reported_in_goal_order(tmp_path: Path) -> None:
    rows = _replay(tmp_path).to_dict()["perGoal"]

    goal_times = [row["goalVideoTimeSec"] for row in rows]
    assert goal_times == [100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0]
    assert rows[0]["matchedLabel"]["shortName"] == "A"
    assert rows[0]["hasActorBox"] is True
    assert rows[1]["matchedLabel"] is None


def test_render_lines_report_scores_and_misses(tmp_path: Path) -> None:
    text = "\n".join(_replay(tmp_path).render_lines())

    assert "Created-cause precision: 1/2 (50.0%)" in text
    assert "isLeadToGoal recall (created + confirmed): 2/4 (50.0%)" in text
    assert "Assist recall: 1/2 (50.0%)" in text
    assert "Created causes with an actor box: 1/2 (50.0%)" in text
    assert "-> MISS" in text
    assert "Missed isLeadToGoal labels:" in text


def test_empty_artifact_reports_zero_denominators(tmp_path: Path) -> None:
    debug_dir, labels_path = _write_inputs(tmp_path, [], [])

    replay = replay_goal_causes(load_goal_causes(debug_dir), load_full_match_truth(labels_path))

    assert replay.to_dict()["createdPrecision"] == {"count": 0, "total": 0, "ratio": None}
    assert "0/0 (n/a)" in "\n".join(replay.render_lines())


def test_lead_to_goal_labels_skip_other_labels(tmp_path: Path) -> None:
    _, labels_path = _write_inputs(tmp_path)

    labels = lead_to_goal_labels(load_full_match_truth(labels_path))

    assert [label.video_time_sec for label in labels] == [98.5, 195.0, 300.0, 598.0]


# ------------------------------------------------------------------ CLI


def _cli(debug_dir: Path, labels_path: Path, *extra: str) -> int:
    return main(
        [
            "replay-goal-causes",
            "--debug-dir",
            str(debug_dir),
            "--labels",
            str(labels_path),
            *extra,
        ]
    )


def test_cli_prints_the_text_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    debug_dir, labels_path = _write_inputs(tmp_path)

    code = _cli(debug_dir, labels_path)

    assert code == 0
    assert "Created-cause precision: 1/2 (50.0%)" in capsys.readouterr().out


def test_cli_prints_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    debug_dir, labels_path = _write_inputs(tmp_path)

    code = _cli(debug_dir, labels_path, "--json", "--tolerance", "1.0")

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["toleranceSec"] == pytest.approx(1.0)
    assert payload["assistRecall"]["count"] == 1


def test_cli_missing_artifact_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, labels_path = _write_inputs(tmp_path)

    code = _cli(tmp_path / "absent", labels_path)

    assert code == 2
    assert "cannot replay the goal back-tracking answers" in capsys.readouterr().err


def test_cli_malformed_artifact_exits_2(tmp_path: Path) -> None:
    debug_dir, labels_path = _write_inputs(tmp_path)
    (debug_dir / "verifier" / "goal_causes.json").write_text("{not json", "utf-8")

    assert _cli(debug_dir, labels_path) == 2


def test_cli_invalid_artifact_exits_2(tmp_path: Path) -> None:
    debug_dir, labels_path = _write_inputs(tmp_path)
    (debug_dir / "verifier" / "goal_causes.json").write_text(json.dumps({"goalCauses": 3}))

    assert _cli(debug_dir, labels_path) == 2


def test_cli_malformed_labels_exit_2(tmp_path: Path) -> None:
    debug_dir, labels_path = _write_inputs(tmp_path)
    labels_path.write_text("[1, 2]", "utf-8")

    assert _cli(debug_dir, labels_path) == 2


def test_cli_non_full_match_labels_exit_2(tmp_path: Path) -> None:
    debug_dir, labels_path = _write_inputs(tmp_path)
    labels_path.write_text(json.dumps({"schemaVersion": "1.0", "events": []}), "utf-8")

    assert _cli(debug_dir, labels_path) == 2


@pytest.mark.parametrize("tolerance", ["-1", "nan", "inf"])
def test_cli_rejects_an_invalid_tolerance(tmp_path: Path, tolerance: str) -> None:
    debug_dir, labels_path = _write_inputs(tmp_path)

    assert _cli(debug_dir, labels_path, "--tolerance", tolerance) == 2
