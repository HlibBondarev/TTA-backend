"""Offline replay of the goal-stoppage cross-check and the clip budget (#181)."""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from video_analyzer.cli import main as cli_main
from video_analyzer.debug.models import (
    StagesArtifact,
    VerdictsArtifact,
    stages_path,
    verdicts_path,
)
from video_analyzer.eval.goal_stoppage_replay import (
    SOURCE_DRAFT_WARNINGS,
    SOURCE_VERDICTS,
    replay_clip_budget,
    replay_goal_stoppages,
)
from video_analyzer.eval.schema import FullMatchGroundTruth
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import WaterPoloProfile
from video_analyzer.verifier.models import GOAL_WITHOUT_STOPPAGE_REASON

PROFILE = WaterPoloProfile()
COMMAND = "replay-goal-stoppages"
DRAFT_FILE = "draft.json"
LABELS_FILE = "labels.json"
TIME_KEY = "videoTimeSec"
FALSE_GOAL_ID = "11111111-1111-1111-1111-111111111111"
WARNINGS = [
    "Verifier dropped anchor StoppageEnd at 67.0s: No restart whistle at 2.0s..",
    "Verifier dropped anchor StoppageEnd at 1223.0s: Play is already live..",
    "Verifier dropped event 'SW' at 1174.0s: Opponent blue-cap player wins the sprint..",
    "Removed unpaired StoppageStart at 61.5s (period 1) superseded by a later start after "
    "verification.",
    "Removed unpaired StoppageStart at 1214.0s (period 1) superseded by a later start after "
    "verification.",
]


def _event(definition, time_sec: float, event_id: str | None = None) -> dict[str, Any]:
    return {
        "id": event_id or str(uuid4()),
        "eventDefinitionId": str(definition),
        "promptCode": "EVT",
        "eventName": "Goal",
        "isPositive": definition != wp.GOAL_CONCEDED,
        TIME_KEY: time_sec,
        "periodNumber": 1,
        "eventConfidence": 0.95,
        "needsReview": False,
        "reviewReasons": [],
    }


def _anchor(kind: str, time_sec: float) -> dict[str, Any]:
    return {"periodNumber": 1, "type": kind, TIME_KEY: time_sec, "confidence": 0.9}


def _draft(warnings: list[str] | None = None) -> dict[str, Any]:
    return {
        "videoMetadata": {"durationSec": 2417.081},
        "modelMetadata": {"verifierModel": "gemini-4-hydrogen"},
        "events": [
            _event(wp.GOAL_CONCEDED, 60.5, FALSE_GOAL_ID),  # e03: false positive
            _event(wp.GOAL, 229.0),  # real goal with a confirmed stoppage
            _event(wp.STEAL, 500.0),
            _event(wp.GOAL_CONCEDED, 1214.0),  # e31: false positive
        ],
        "timeAnchors": [_anchor("StoppageStart", 230.0), _anchor("StoppageEnd", 255.0)],
        "diagnostics": {
            "warnings": WARNINGS if warnings is None else warnings,
            "geminiUsage": {"pass1": {"estimatedCost": {"totalCostUsd": 0.8}}},
        },
    }


def _truth() -> FullMatchGroundTruth:
    return FullMatchGroundTruth.model_validate(_truth_payload())


def _truth_payload() -> dict[str, Any]:
    return {
        "schemaVersion": "1.0-ground-truth",
        "sportId": str(wp.SPORT_ID),
        "groundTruthEvents": [
            {
                "source": "gt_01",
                TIME_KEY: 229.0,
                "periodNumber": 1,
                "eventDefinitionId": str(wp.GOAL),
                "shortName": "G",
                "isPositive": True,
                "isLeadToGoal": False,
            },
            {
                "source": "gt_02",
                TIME_KEY: 1215.0,
                "periodNumber": 1,
                "eventDefinitionId": str(wp.SHOT_ON_GOAL),
                "shortName": "SOG",
                "isPositive": True,
                "isLeadToGoal": False,
            },
        ],
        "groundTruthTimeAnchors": [],
    }


def _times(draft: dict[str, Any]) -> list[float]:
    return [item[TIME_KEY] for item in draft["events"]]


# ------------------------------------------------------------------ replay


def test_legacy_draft_drops_the_goals_whose_stoppage_end_was_rejected() -> None:
    draft = _draft()
    original = copy.deepcopy(draft)

    replay = replay_goal_stoppages(draft, PROFILE)

    assert _times(replay.draft) == [229.0, 500.0]
    assert draft == original  # the input is never modified
    assert replay.source == SOURCE_DRAFT_WARNINGS
    assert replay.assumed_drop_confidence == 1.0
    assert [(g.video_time_sec, g.action) for g in replay.goals] == [
        (60.5, "dropped"),
        (229.0, "kept"),
        (1214.0, "dropped"),
    ]
    assert replay.goals[0].rejected_anchor == "StoppageEnd at 67.0s"


def test_a_weak_assumed_confidence_only_flags_the_goals() -> None:
    replay = replay_goal_stoppages(_draft(), PROFILE, assumed_drop_confidence=0.5)

    assert _times(replay.draft) == [60.5, 229.0, 500.0, 1214.0]
    flagged = [item for item in replay.draft["events"] if item["needsReview"]]
    assert [item[TIME_KEY] for item in flagged] == [60.5, 1214.0]
    assert all(item["reviewReasons"] == [GOAL_WITHOUT_STOPPAGE_REASON] for item in flagged)


def test_replay_is_idempotent() -> None:
    first = replay_goal_stoppages(_draft(), PROFILE, assumed_drop_confidence=0.5)
    second = replay_goal_stoppages(first.draft, PROFILE, assumed_drop_confidence=0.5)

    assert second.draft == first.draft


def test_replay_without_rejections_changes_nothing() -> None:
    replay = replay_goal_stoppages(_draft(warnings=[]), PROFILE)

    assert _times(replay.draft) == [60.5, 229.0, 500.0, 1214.0]
    assert all(goal.action == "kept" for goal in replay.goals)


def test_ground_truth_scores_real_and_false_goals() -> None:
    truth = _truth()
    truth.v3_model_comparisons = []

    replay = replay_goal_stoppages(_draft(), PROFILE, truth=truth, tolerance_sec=5.0)

    assert [g.real_goal for g in replay.goals] == [False, True, False]
    assert replay.to_dict()["groundTruth"] == {
        "realGoalsBefore": 1,
        "realGoalsAfter": 1,
        "falseGoalsBefore": 2,
        "falseGoalsAfter": 0,
    }


def test_tolerance_boundary_is_inclusive() -> None:
    draft = _draft(warnings=[])
    draft["events"] = [_event(wp.GOAL, 234.0)]

    real = replay_goal_stoppages(draft, PROFILE, truth=_truth(), tolerance_sec=5.0)
    false = replay_goal_stoppages(draft, PROFILE, truth=_truth(), tolerance_sec=4.999)

    assert real.goals[0].real_goal is True
    assert false.goals[0].real_goal is False


def _verdicts(confidence: float) -> VerdictsArtifact:
    record = {
        "item_id": 1,
        "item_kind": "anchor",
        "video_time_sec": 255.0,
        "period_number": 1,
        "label": "StoppageEnd",
        "clip_start_sec": 252.0,
        "clip_end_sec": 270.0,
        "fps": 4,
        "status": "verdict",
        "verdict": "drop",
        "confidence": confidence,
        "survived": False,
    }
    start = {**record, "item_id": 2, "video_time_sec": 230.0, "label": "StoppageStart"}
    start.update(verdict="keep", survived=True)
    return VerdictsArtifact(job_id=uuid4(), verifier_enabled=True, verdicts=[start, record])


@pytest.mark.parametrize(("confidence", "action"), [(0.9, "dropped"), (0.6, "flagged")])
def test_recorded_verdicts_supply_the_real_confidence(confidence: float, action: str) -> None:
    replay = replay_goal_stoppages(_draft(), PROFILE, verdicts=_verdicts(confidence))

    assert replay.source == SOURCE_VERDICTS
    assert replay.assumed_drop_confidence is None
    assert [(g.video_time_sec, g.action) for g in replay.goals] == [
        (60.5, "kept"),
        (229.0, action),
        (1214.0, "kept"),
    ]


@pytest.mark.parametrize("confidence", [-0.1, 1.1])
def test_assumed_confidence_must_be_a_probability(confidence: float) -> None:
    draft = _draft()

    with pytest.raises(ValueError, match="between 0 and 1"):
        replay_goal_stoppages(draft, PROFILE, assumed_drop_confidence=confidence)


def test_replay_rejects_a_non_draft_payload() -> None:
    with pytest.raises(ValueError, match="'events'"):
        replay_goal_stoppages({"events": "nope"}, PROFILE)


# ------------------------------------------------------------------ clip budget


def test_clip_budget_counts_dropped_candidates_and_deducts_pass1_spend() -> None:
    estimate, remaining = replay_clip_budget(_draft(), PROFILE)

    # 4 events + 1 dropped event; 2 anchors + 2 dropped ends + 2 superseded starts.
    assert estimate.event_count == 5
    assert estimate.anchor_count == 6
    assert estimate.clip_sec > estimate.baseline_clip_sec
    assert remaining == pytest.approx(0.12 * 2417.081 / 60.0 - 0.8)
    assert estimate.fits(remaining)


# ------------------------------------------------------------------ CLI


def _write(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_cli_replays_scores_and_writes_both_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    labels = _write(tmp_path / LABELS_FILE, _truth_payload())
    draft_out, json_out = tmp_path / "out" / "draft.json", tmp_path / "out" / "summary.json"

    status = cli_main(
        [
            COMMAND,
            "--draft",
            str(draft),
            "--labels",
            str(labels),
            "--draft-out",
            str(draft_out),
            "--json-out",
            str(json_out),
        ]
    )

    assert status == 0
    out = capsys.readouterr().out
    assert "Goals dropped: 2, flagged for review: 0" in out
    assert "Real goals: 1 -> 1; false goals: 2 -> 0" in out
    assert "Verifier clip budget:" in out
    assert _times(json.loads(draft_out.read_text(encoding="utf-8"))) == [229.0, 500.0]
    summary = json.loads(json_out.read_text(encoding="utf-8"))
    assert summary["clipBudget"]["fitsDefaultBudget"] is True
    assert summary["clipBudget"]["settingsSource"] == "defaults"
    assert "Default settings (not the run's): Verifier clip budget:" in out


@pytest.mark.parametrize("flag", ["--json-out", "--draft-out"])
def test_cli_never_overwrites_the_input_draft(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    before = draft.read_text(encoding="utf-8")

    status = cli_main([COMMAND, "--draft", str(draft), flag, str(draft)])

    assert status == 2
    assert draft.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--assumed-drop-confidence", "1.5"], "between 0 and 1"),
        (["--tolerance-sec", "-1"], "--tolerance-sec"),
        (["--tolerance-sec", "nan"], "--tolerance-sec"),
        (["--labels", "missing.json"], "input file not found"),
    ],
)
def test_cli_rejects_invalid_arguments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str], message: str
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())

    assert cli_main([COMMAND, "--draft", str(draft), *extra]) == 2
    assert message in capsys.readouterr().err


def test_cli_rejects_identical_outputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    out = str(tmp_path / "same.json")

    assert cli_main([COMMAND, "--draft", str(draft), "--draft-out", out, "--json-out", out]) == 2
    assert "must be different files" in capsys.readouterr().err


def test_cli_reads_verdicts_from_the_debug_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    debug_dir = tmp_path / "debug"
    path = verdicts_path(debug_dir)
    path.parent.mkdir(parents=True)
    _write(path, _verdicts(0.9).model_dump(mode="json", by_alias=True))

    assert cli_main([COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir)]) == 0
    out = capsys.readouterr().out
    assert "judgements from verdicts" in out
    assert "dropped goal at 229.0s: rejected StoppageEnd at 255.0s" in out


def test_cli_notes_a_debug_dir_without_verdicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    debug_dir = tmp_path / "debug"
    debug_dir.mkdir()

    assert cli_main([COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir)]) == 0
    captured = capsys.readouterr()
    assert "no verifier verdicts" in captured.err
    assert "judgements from draft_warnings" in captured.out


# ------------------------------------------------------------------ review follow-ups


# Kept start (10 s, #211) and end (18 s), two dropped ends (18 s) and two superseded starts (10 s).
_ANCHOR_CLIP_SEC = 10.0 + 18.0 + 2 * 18.0 + 2 * 10.0


def test_dropped_events_keep_their_count_and_window_when_no_event_survived() -> None:
    draft = _draft()
    draft["events"] = []

    estimate, _ = replay_clip_budget(draft, PROFILE)

    assert estimate.event_count == 1
    without_events, _ = replay_clip_budget({**draft, "diagnostics": {"warnings": []}}, PROFILE)
    assert without_events.event_count == 0
    assert estimate.clip_sec == _ANCHOR_CLIP_SEC + 15.0


def test_a_dropped_event_gets_the_profile_bound_not_the_surviving_maximum() -> None:
    draft = _draft()
    draft["events"] = [_event(wp.STEAL, 500.0)]  # a 7 s window survives

    estimate, _ = replay_clip_budget(draft, PROFILE)

    assert estimate.clip_sec == _ANCHOR_CLIP_SEC + 7.0 + 15.0


def test_recorded_verdicts_keep_unjudged_starts_as_barriers() -> None:
    verdicts = _verdicts(0.9)
    barrier = verdicts.verdicts[0].model_copy(
        update={"video_time_sec": 240.0, "status": "missing", "verdict": None, "confidence": None}
    )
    verdicts.verdicts.insert(1, barrier)

    replay = replay_goal_stoppages(_draft(), PROFILE, verdicts=verdicts)

    assert all(goal.action == "kept" for goal in replay.goals)


def _debug_dir_with_verdicts(tmp_path: Path) -> Path:
    debug_dir = tmp_path / "debug"
    path = verdicts_path(debug_dir)
    path.parent.mkdir(parents=True)
    _write(path, _verdicts(0.9).model_dump(mode="json", by_alias=True))
    return debug_dir


@pytest.mark.parametrize("flag", ["--json-out", "--draft-out"])
def test_cli_never_overwrites_the_consumed_verdicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    debug_dir = _debug_dir_with_verdicts(tmp_path)
    verdicts = verdicts_path(debug_dir)
    before = verdicts.read_text(encoding="utf-8")

    status = cli_main(
        [COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir), flag, str(verdicts)]
    )

    assert status == 2
    assert verdicts.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("flag", ["--json-out", "--draft-out"])
def test_cli_never_overwrites_the_verdicts_through_a_hard_link(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    debug_dir = _debug_dir_with_verdicts(tmp_path)
    verdicts = verdicts_path(debug_dir)
    before = verdicts.read_text(encoding="utf-8")
    link = tmp_path / "linked.json"
    os.link(verdicts, link)

    status = cli_main(
        [COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir), flag, str(link)]
    )

    assert status == 2
    assert verdicts.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("flag", ["--json-out", "--draft-out"])
def test_cli_never_overwrites_the_inputs_through_a_symlink(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    debug_dir = _debug_dir_with_verdicts(tmp_path)
    verdicts = verdicts_path(debug_dir)
    before = verdicts.read_text(encoding="utf-8")
    link = tmp_path / "symlinked.json"
    try:
        link.symlink_to(verdicts)
    except OSError:
        pytest.skip("symbolic links are not permitted on this system")

    status = cli_main(
        [COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir), flag, str(link)]
    )

    assert status == 2
    assert verdicts.read_text(encoding="utf-8") == before


def test_cli_never_overwrites_the_draft_through_a_hard_link(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    before = draft.read_text(encoding="utf-8")
    link = tmp_path / "draft_link.json"
    os.link(draft, link)

    assert cli_main([COMMAND, "--draft", str(draft), "--json-out", str(link)]) == 2
    assert draft.read_text(encoding="utf-8") == before


def _debug_dir_with_bundle(tmp_path: Path) -> tuple[Path, Path]:
    """A valid debug dir with verdicts and the stages artifact the bundle loader also reads."""
    debug_dir = _debug_dir_with_verdicts(tmp_path)
    verdicts = json.loads(verdicts_path(debug_dir).read_text(encoding="utf-8"))
    stages = StagesArtifact(job_id=verdicts["jobId"])
    other = stages_path(debug_dir)
    other.parent.mkdir(parents=True)
    _write(other, stages.model_dump(mode="json", by_alias=True))
    return debug_dir, other


def test_debug_bundle_fixture_loads_so_the_output_check_is_what_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    debug_dir, _ = _debug_dir_with_bundle(tmp_path)
    json_out = tmp_path / "summary.json"

    status = cli_main(
        [COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir), "--json-out", str(json_out)]
    )

    assert status == 0
    assert json_out.is_file()


def _link_directory(link: Path, target: Path) -> None:
    """Symlink ``link`` to the directory ``target`` (a junction on Windows without privilege)."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        if sys.platform != "win32":
            pytest.skip("directory symlinks are not permitted on this system")
    import _winapi

    _winapi.CreateJunction(str(target), str(link))


@pytest.mark.parametrize("flag", ["--json-out", "--draft-out"])
def test_cli_protects_verdicts_read_through_a_symlinked_artifact_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    real = _debug_dir_with_verdicts(tmp_path / "real")
    debug_dir = tmp_path / "debug"
    debug_dir.mkdir()
    _link_directory(verdicts_path(debug_dir).parent, verdicts_path(real).parent)
    target = verdicts_path(real)
    before = target.read_text(encoding="utf-8")

    status = cli_main(
        [COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir), flag, str(target)]
    )

    assert status == 2
    assert target.read_text(encoding="utf-8") == before
    assert "must not overwrite" in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--json-out", "--draft-out"])
def test_cli_never_overwrites_any_artifact_in_the_debug_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    debug_dir, other = _debug_dir_with_bundle(tmp_path)
    before = other.read_text(encoding="utf-8")

    status = cli_main(
        [COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir), flag, str(other)]
    )

    assert status == 2
    assert other.read_text(encoding="utf-8") == before
    assert "must not overwrite" in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--json-out", "--draft-out"])
def test_cli_never_overwrites_a_debug_artifact_through_a_hard_link(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _draft())
    debug_dir, other = _debug_dir_with_bundle(tmp_path)
    before = other.read_text(encoding="utf-8")
    link = tmp_path / "stages_link.json"
    os.link(other, link)

    status = cli_main(
        [COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir), flag, str(link)]
    )

    assert status == 2
    assert other.read_text(encoding="utf-8") == before
    assert "must not overwrite" in capsys.readouterr().err


def test_goals_removed_by_the_cross_check_count_as_verified_events() -> None:
    warnings = [
        f"{GOAL_WITHOUT_STOPPAGE_REASON}: dropped goal 'Goal' at 60.5s; the verifier rejected "
        "its StoppageEnd at 67.0s (confidence 0.90).",
        f"{GOAL_WITHOUT_STOPPAGE_REASON}: flagged for review goal 'Goal' at 100.5s; the verifier "
        "rejected its StoppageEnd at 108.0s (confidence 0.60).",
    ]
    draft = _draft(warnings=warnings)
    draft["events"] = []

    estimate, _ = replay_clip_budget(draft, PROFILE)

    # The dropped goal was verified (15 s window); the flagged goal is still in the draft.
    assert estimate.event_count == 1
    assert estimate.clip_sec == 10.0 + 18.0 + 15.0
