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
from video_analyzer.config import Settings
from video_analyzer.debug.models import (
    StagesArtifact,
    VerdictArtifactRecord,
    VerdictsArtifact,
    stages_path,
    verdicts_path,
)
from video_analyzer.eval.full_match import MatchMode, evaluate_full_match
from video_analyzer.eval.goal_cause_replay import load_full_match_truth
from video_analyzer.eval.goal_stoppage_replay import (
    SOURCE_DRAFT_WARNINGS,
    SOURCE_VERDICTS,
    replay_clip_budget,
    replay_goal_stoppages,
    too_short_stoppages,
)
from video_analyzer.eval.schema import EvalDraft, FullMatchGroundTruth
from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.pass1.stoppage_plausibility import (
    STOPPAGE_TOO_SHORT,
    StoppageRules,
    enforce_stoppage_plausibility,
)
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.schemas.request import FinalScoreHint
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import WaterPoloProfile
from video_analyzer.verifier.models import (
    FINAL_SCORE_MISMATCH_REASON,
    GOAL_WITHOUT_STOPPAGE_REASON,
    SHORT_GOAL_STOPPAGE_REASON,
    VerdictKind,
    VerdictStatus,
)

PROFILE = WaterPoloProfile()
ROOT = Path(__file__).resolve().parents[1]
V5_DRAFT = ROOT / "output" / "full_match_v5_draft.json"
V5_DEBUG_DIR = ROOT / "debug" / "full_match_v5"
FULL_MATCH_TRUTH = ROOT / "eval_labels" / "full_match_ground_truth.json"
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


def test_replay_without_rejections_only_flags_goals_without_a_stoppage() -> None:
    replay = replay_goal_stoppages(_draft(warnings=[]), PROFILE)

    assert _times(replay.draft) == [60.5, 229.0, 500.0, 1214.0]
    # Only the goal at 229.0 s has a stoppage in the draft (#233).
    assert [goal.action for goal in replay.goals] == ["flagged", "kept", "flagged"]
    assert all(goal.rejected_anchor is None for goal in replay.goals)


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
    # The other two goals have no stoppage at all, judged or not: review only (#233).
    assert [(g.video_time_sec, g.action) for g in replay.goals] == [
        (60.5, "flagged"),
        (229.0, action),
        (1214.0, "flagged"),
    ]
    assert replay.goals[1].rejected_anchor == "StoppageEnd at 255.0s"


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


def test_clip_budget_prices_a_tiered_draft_per_tier() -> None:
    legacy = _draft()
    tiered = copy.deepcopy(legacy)
    tiered["modelMetadata"]["verifierFastModel"] = "fast-model"
    # The default prices of both tiers are the same since 2027, so the fast one gets its own.
    settings = Settings.model_construct(
        gemini_model_pricing_usd_per_1m={
            "gemini-4-hydrogen": {"input": 1.5, "output": 7.5},
            "fast-model": {"input": 0.5, "output": 3.0},
        }
    )

    single, _ = replay_clip_budget(legacy, PROFILE, settings)
    split, _ = replay_clip_budget(tiered, PROFILE, settings)

    # Single: 5 events -> 2 calls, 6 anchors -> 2 calls. Tiered: the 3 goals and the dropped event
    # (longest window: a goal) -> 1 strong call; the steal -> 1 and the anchors -> 2 fast calls.
    assert (single.call_count, split.call_count) == (4, 4)
    assert split.clip_sec == single.clip_sec
    assert split.prompt_tokens == single.prompt_tokens
    assert split.backtrack == single.backtrack, "back-tracking stays on the strong model"
    assert single.cost_usd is not None
    assert split.cost_usd is not None
    assert split.cost_usd < single.cost_usd


@pytest.mark.parametrize("fast_model", [None, "", 7, "gemini-4-hydrogen"])
def test_clip_budget_stays_single_tier_without_a_second_model(fast_model: object) -> None:
    draft = _draft()
    draft["modelMetadata"]["verifierFastModel"] = fast_model

    assert replay_clip_budget(draft, PROFILE) == replay_clip_budget(_draft(), PROFILE)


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

    assert replay.goals[1].video_time_sec == 229.0
    assert replay.goals[1].action == "kept"
    assert all(goal.rejected_anchor is None for goal in replay.goals)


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


# ------------------------------------------------------------------ post-refinement replay


SHORT_STOPPAGE_WARNING = (
    f"{STOPPAGE_TOO_SHORT}: dropped stoppage 1119.0s-1125.0s (period 2): 6.0s is shorter than "
    "the 7.0s minimum."
)


def _refined_draft() -> dict[str, Any]:
    """The v5 goals of #233 and #236, out of order as in the v5 draft."""

    def event(definition, time_sec: float, period: int) -> dict[str, Any]:
        return {**_event(definition, time_sec), "periodNumber": period}

    def pair(start_sec: float, end_sec: float, period: int) -> list[dict[str, Any]]:
        return [
            {**_anchor("StoppageStart", start_sec), "periodNumber": period},
            {**_anchor("StoppageEnd", end_sec), "periodNumber": period},
        ]

    return {
        "videoMetadata": {"durationSec": 2417.081},
        "modelMetadata": {"verifierModel": "gemini-4-hydrogen"},
        "events": [
            event(wp.GOAL_CONCEDED, 99.5, 1),  # 9 s stoppage
            event(wp.GOAL_CONCEDED, 1118.0, 2),  # its 6 s stoppage was dropped
            event(wp.GOAL, 1212.5, 3),  # 13 s stoppage
            event(wp.GOAL_CONCEDED, 801.0, 2),  # 17 s stoppage
            event(wp.GOAL_CONCEDED, 2103.5, 4),  # no stoppage
            event(wp.STEAL, 1900.0, 4),
        ],
        "timeAnchors": [
            *pair(101.0, 110.0, 1),
            *pair(802.0, 819.0, 2),
            *pair(1214.0, 1227.0, 3),
            *pair(2109.5, 2129.5, 4),
        ],
        "diagnostics": {"warnings": [SHORT_STOPPAGE_WARNING]},
    }


def _kept_verdicts(reason: str | None, **end_verdict: Any) -> VerdictsArtifact:
    """Keep verdicts of the 101.0-110.0 s and the dropped 1119.0-1125.0 s stoppage.

    The first start has the given reason; ``end_verdict`` changes the verdict of both ends. A
    ``moved_sec`` there is how far the verdict moved the end to its final time.
    """
    base = _verdicts(0.95).verdicts[0]
    moved_sec = end_verdict.pop("moved_sec", 0.0)

    def end(final_sec: float) -> VerdictArtifactRecord:
        times = {"video_time_sec": final_sec - moved_sec, "final_video_time_sec": final_sec}
        return base.model_copy(update={"label": "StoppageEnd", **times, **end_verdict})

    verdicts = [
        base.model_copy(update={"video_time_sec": 101.0, "stoppage_reason": reason}),
        end(110.0),
        base.model_copy(update={"video_time_sec": 1119.0}),
        end(1125.0),
    ]
    return VerdictsArtifact(job_id=uuid4(), verifier_enabled=True, verdicts=verdicts)


def _anchor_times(draft: dict[str, Any]) -> list[float]:
    return [item[TIME_KEY] for item in draft["timeAnchors"]]


def test_post_refinement_check_is_replayed_and_events_are_sorted() -> None:
    draft = _refined_draft()
    original = copy.deepcopy(draft)

    replay = replay_goal_stoppages(draft, PROFILE, verdicts=_kept_verdicts("goal"))

    assert draft == original
    assert _times(replay.draft) == [801.0, 1212.5, 1900.0, 2103.5]
    assert [(g.video_time_sec, g.action, g.reasons) for g in replay.goals] == [
        (99.5, "dropped", (SHORT_GOAL_STOPPAGE_REASON,)),
        (801.0, "kept", ()),
        (1118.0, "dropped", (STOPPAGE_TOO_SHORT,)),
        (1212.5, "flagged", (SHORT_GOAL_STOPPAGE_REASON,)),
        (2103.5, "flagged", (GOAL_WITHOUT_STOPPAGE_REASON,)),
    ]
    reasons = {item[TIME_KEY]: item["reviewReasons"] for item in replay.draft["events"]}
    assert reasons == {
        801.0: [],
        1212.5: [SHORT_GOAL_STOPPAGE_REASON],
        1900.0: [],
        2103.5: [GOAL_WITHOUT_STOPPAGE_REASON],
    }
    needs_review = [i[TIME_KEY] for i in replay.draft["events"] if i["needsReview"]]
    assert needs_review == [1212.5, 2103.5]


def test_the_stoppage_of_a_dropped_goal_is_removed_with_its_goal_reason() -> None:
    replay = replay_goal_stoppages(_refined_draft(), PROFILE, verdicts=_kept_verdicts("goal"))

    assert _anchor_times(replay.draft) == [802.0, 819.0, 1214.0, 1227.0, 2109.5, 2129.5]
    assert replay.to_dict()["removedAnchors"] == [
        {"type": "StoppageStart", TIME_KEY: 101.0, "periodNumber": 1},
        {"type": "StoppageEnd", TIME_KEY: 110.0, "periodNumber": 1},
    ]


@pytest.mark.parametrize("reason", ["timeout", None])
def test_the_stoppage_of_a_dropped_goal_stays_without_a_goal_reason(reason: str | None) -> None:
    replay = replay_goal_stoppages(_refined_draft(), PROFILE, verdicts=_kept_verdicts(reason))

    assert 99.5 not in _times(replay.draft)
    assert _anchor_times(replay.draft) == _anchor_times(_refined_draft())
    assert replay.removed_anchors == []


def test_too_short_stoppages_are_rebuilt_from_the_draft_warnings() -> None:
    draft = _draft(warnings=[*WARNINGS, SHORT_STOPPAGE_WARNING, "STOPPAGE_TOO_SHORT: garbled"])

    anchors = too_short_stoppages(draft)

    assert [(a.type.value, a.video_time_sec, a.period_number) for a in anchors] == [
        ("StoppageStart", 1119.0, 2),
        ("StoppageEnd", 1125.0, 2),
    ]


def test_a_real_refinement_warning_can_be_rebuilt() -> None:
    """The replay's pattern follows the wording of the pipeline warning."""
    pair = [
        Pass1AnchorCandidate(1119.0, 2, TimeAnchorType.STOPPAGE_START, 0.9),
        Pass1AnchorCandidate(1125.0, 2, TimeAnchorType.STOPPAGE_END, 0.9),
    ]
    result = enforce_stoppage_plausibility(pair, StoppageRules.for_profile(PROFILE))

    rebuilt = too_short_stoppages({"diagnostics": {"warnings": result.warnings}})

    assert [(a.type, a.video_time_sec, a.period_number) for a in rebuilt] == [
        (a.type, a.video_time_sec, a.period_number) for a in result.dropped
    ]


def _too_short_flags(draft: dict[str, Any], verdicts: VerdictsArtifact | None = None) -> list[bool]:
    return [anchor.verified for anchor in too_short_stoppages(draft, verdicts)]


@pytest.mark.parametrize(
    "end_verdict",
    [{"verdict": VerdictKind.KEEP}, {"verdict": VerdictKind.RETIME, "moved_sec": 2.0}],
    ids=["keep", "accepted-retime"],
)
def test_a_confirmed_stoppage_end_drops_the_goal(end_verdict: dict[str, Any]) -> None:
    verdicts = _kept_verdicts("goal", **end_verdict)

    replay = replay_goal_stoppages(_refined_draft(), PROFILE, verdicts=verdicts)

    assert _too_short_flags(_refined_draft(), verdicts) == [True, True]
    assert [g.video_time_sec for g in replay.goals if g.action == "dropped"] == [99.5, 1118.0]
    assert [anchor.video_time_sec for anchor in replay.removed_anchors] == [101.0, 110.0]


@pytest.mark.parametrize(
    "end_verdict",
    [
        {"status": VerdictStatus.MISSING, "verdict": None},
        {"status": VerdictStatus.SKIPPED, "verdict": None},
        {"status": VerdictStatus.SKIPPED, "verdict": VerdictKind.KEEP},
        {"verdict": VerdictKind.RELABEL},
        # The pipeline keeps the end of a rejected re-time at its time, unverified.
        {"verdict": VerdictKind.RETIME, "moved_sec": 0.0},
    ],
    ids=["missing", "skipped", "skipped-with-keep", "relabel", "rejected-retime"],
)
def test_an_unconfirmed_stoppage_end_only_flags_the_goal(end_verdict: dict[str, Any]) -> None:
    verdicts = _kept_verdicts("goal", **end_verdict)

    replay = replay_goal_stoppages(_refined_draft(), PROFILE, verdicts=verdicts)

    assert _too_short_flags(_refined_draft(), verdicts) == [True, False]
    outcomes = {g.video_time_sec: (g.action, g.reasons) for g in replay.goals}
    assert outcomes[99.5] == ("flagged", (SHORT_GOAL_STOPPAGE_REASON,))
    assert outcomes[1118.0] == ("flagged", (GOAL_WITHOUT_STOPPAGE_REASON,))
    assert replay.removed_anchors == []
    assert _anchor_times(replay.draft) == _anchor_times(_refined_draft())


def test_verdicts_of_a_disabled_verifier_confirm_no_stoppage() -> None:
    disabled = VerdictsArtifact(job_id=uuid4(), verifier_enabled=False, verdicts=[])

    replay = replay_goal_stoppages(_refined_draft(), PROFILE, verdicts=disabled)

    assert _too_short_flags(_refined_draft(), disabled) == [False, False]
    assert not any(goal.action == "dropped" for goal in replay.goals)


@pytest.mark.parametrize("model", ["gemini-4-hydrogen", None])
def test_without_verdicts_short_stoppages_only_flag_the_goals(model: str | None) -> None:
    # The pipeline names the verifier model even when the verifier was disabled or failed open.
    draft = {**_refined_draft(), "modelMetadata": {"verifierModel": model}}

    replay = replay_goal_stoppages(draft, PROFILE)

    assert _too_short_flags(draft) == [False, False]
    outcomes = {g.video_time_sec: (g.action, g.reasons) for g in replay.goals}
    assert outcomes[99.5] == ("flagged", (SHORT_GOAL_STOPPAGE_REASON,))
    assert outcomes[1118.0] == ("flagged", (GOAL_WITHOUT_STOPPAGE_REASON,))
    assert replay.removed_anchors == []


# ------------------------------------------------------------------ final score replay


def _reasons(draft: dict[str, Any]) -> dict[float, list[str]]:
    return {item[TIME_KEY]: item["reviewReasons"] for item in draft["events"]}


def test_final_score_mismatch_flags_the_excess_goals_and_drops_none() -> None:
    score = FinalScoreHint(tracked=1, opponent=1)

    replay = replay_goal_stoppages(
        _refined_draft(), PROFILE, verdicts=_kept_verdicts("goal"), final_score=score
    )

    # 1212.5 s is the only tracked goal left; the opponent has 801.0 s and 2103.5 s.
    assert _times(replay.draft) == [801.0, 1212.5, 1900.0, 2103.5]
    flagged = [
        item[TIME_KEY]
        for item in replay.draft["events"]
        if FINAL_SCORE_MISMATCH_REASON in item["reviewReasons"]
    ]
    assert flagged == [801.0, 2103.5]
    assert replay.goals[1].reasons == (FINAL_SCORE_MISMATCH_REASON,)
    assert replay.goals[1].action == "flagged"
    assert replay.warnings[-1].startswith(f"{FINAL_SCORE_MISMATCH_REASON}: detected 1-2")


def test_matching_final_score_adds_nothing() -> None:
    verdicts = _kept_verdicts("goal")
    plain = replay_goal_stoppages(_refined_draft(), PROFILE, verdicts=verdicts)

    scored = replay_goal_stoppages(
        _refined_draft(),
        PROFILE,
        verdicts=verdicts,
        final_score=FinalScoreHint(tracked=1, opponent=2),
    )

    assert scored.warnings == plain.warnings
    assert [g.reasons for g in scored.goals] == [g.reasons for g in plain.goals]


def _scored_draft(tracked: int, opponent: int) -> dict[str, Any]:
    """The replayed draft saved with this final score: goals 801.0, 1212.5 (tracked), 2103.5 s."""
    return replay_goal_stoppages(
        _refined_draft(),
        PROFILE,
        verdicts=_kept_verdicts("goal"),
        final_score=FinalScoreHint(tracked=tracked, opponent=opponent),
    ).draft


def test_a_corrected_final_score_removes_the_stale_reason_from_the_saved_draft() -> None:
    draft = _scored_draft(0, 0)
    assert all(FINAL_SCORE_MISMATCH_REASON in _reasons(draft)[t] for t in (801.0, 1212.5, 2103.5))

    replay = replay_goal_stoppages(
        draft, PROFILE, final_score=FinalScoreHint(tracked=1, opponent=2)
    )

    assert _reasons(replay.draft) == {
        801.0: [],
        1212.5: [SHORT_GOAL_STOPPAGE_REASON],
        1900.0: [],
        2103.5: [GOAL_WITHOUT_STOPPAGE_REASON],
    }
    needs_review = {item[TIME_KEY]: item["needsReview"] for item in replay.draft["events"]}
    assert needs_review == {801.0: True, 1212.5: True, 1900.0: False, 2103.5: True}
    assert (replay.goals[0].action, replay.goals[0].reasons) == ("kept", ())


def test_a_final_score_mismatch_can_move_to_the_other_team() -> None:
    draft = _scored_draft(1, 1)  # one opponent goal too many

    replay = replay_goal_stoppages(
        draft, PROFILE, final_score=FinalScoreHint(tracked=0, opponent=2)
    )

    assert _reasons(replay.draft) == {
        801.0: [],
        1212.5: [SHORT_GOAL_STOPPAGE_REASON, FINAL_SCORE_MISMATCH_REASON],
        1900.0: [],
        2103.5: [GOAL_WITHOUT_STOPPAGE_REASON],
    }


# ------------------------------------------------------------------ goal links


def _linked_draft() -> dict[str, Any]:
    """The refined draft with a linked assist before the goals at 99.5 s and 1212.5 s."""
    draft = _refined_draft()
    draft["events"][0].update(eventDefinitionId=str(wp.GOAL), isPositive=True)
    draft["events"] += [
        {**_event(wp.ASSIST, 97.0), "isLeadToGoal": True},
        {**_event(wp.ASSIST, 1210.0), "periodNumber": 3, "isLeadToGoal": True},
    ]
    return draft


def _linked_causes(draft: dict[str, Any]) -> list[float]:
    return [item[TIME_KEY] for item in draft["events"] if item.get("isLeadToGoal")]


def test_the_cause_of_a_dropped_goal_is_unlinked_and_other_links_stay() -> None:
    replay = replay_goal_stoppages(_linked_draft(), PROFILE, verdicts=_kept_verdicts("goal"))

    assert 99.5 not in _times(replay.draft)
    assert 97.0 in _times(replay.draft)
    assert _linked_causes(replay.draft) == [1210.0]


def test_a_goal_dropped_by_the_verifier_cross_check_unlinks_its_cause() -> None:
    draft = _draft()
    draft["events"][0].update(eventDefinitionId=str(wp.GOAL), isPositive=True)
    draft["events"].append({**_event(wp.ASSIST, 58.0), "isLeadToGoal": True})

    replay = replay_goal_stoppages(draft, PROFILE)

    assert 60.5 not in _times(replay.draft)
    assert _linked_causes(replay.draft) == []


def test_links_are_left_alone_when_nothing_was_removed() -> None:
    draft = _linked_draft()
    # The linker would never link this one: no goal follows it.
    draft["events"].append({**_event(wp.ASSIST, 2300.0), "periodNumber": 4, "isLeadToGoal": True})

    replay = replay_goal_stoppages(draft, PROFILE)

    assert not any(goal.action == "dropped" for goal in replay.goals)
    assert _linked_causes(replay.draft) == [97.0, 1210.0, 2300.0]


# ------------------------------------------------------------------ warnings and budget


def test_replayed_warnings_are_added_to_the_draft_copy_once() -> None:
    score = FinalScoreHint(tracked=0, opponent=0)
    verdicts = _kept_verdicts("goal")

    first = replay_goal_stoppages(_refined_draft(), PROFILE, verdicts=verdicts, final_score=score)
    second = replay_goal_stoppages(first.draft, PROFILE, verdicts=verdicts, final_score=score)

    warnings = first.draft["diagnostics"]["warnings"]
    assert warnings == [SHORT_STOPPAGE_WARNING, *first.warnings]
    assert second.draft["events"] == first.draft["events"]
    assert second.draft["timeAnchors"] == first.draft["timeAnchors"]
    assert second.draft["diagnostics"] == first.draft["diagnostics"]


def test_clip_budget_still_counts_what_the_post_refinement_check_removed() -> None:
    draft = _refined_draft()
    before, _ = replay_clip_budget(draft, PROFILE)

    replayed = replay_goal_stoppages(draft, PROFILE, verdicts=_kept_verdicts("goal")).draft
    after, _ = replay_clip_budget(replayed, PROFILE)

    assert len(replayed["events"]) == len(draft["events"]) - 2
    assert len(replayed["timeAnchors"]) == len(draft["timeAnchors"]) - 2
    assert after.event_count == before.event_count
    assert after.anchor_count == before.anchor_count == 8


def test_clip_budget_counts_a_cascaded_anchor_the_draft_still_has_once() -> None:
    draft = _refined_draft()
    replayed = replay_goal_stoppages(draft, PROFILE, verdicts=_kept_verdicts("goal")).draft
    replayed["timeAnchors"] = draft["timeAnchors"]

    estimate, _ = replay_clip_budget(replayed, PROFILE)

    assert estimate.anchor_count == 8


def test_cli_replays_the_post_refinement_check_and_the_final_score(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _refined_draft())
    debug_dir = tmp_path / "debug"
    path = verdicts_path(debug_dir)
    path.parent.mkdir(parents=True)
    _write(path, _kept_verdicts("goal").model_dump(mode="json", by_alias=True))
    draft_out, json_out = tmp_path / "out.json", tmp_path / "summary.json"

    status = cli_main(
        [
            COMMAND,
            "--draft",
            str(draft),
            "--debug-dir",
            str(debug_dir),
            "--final-score",
            "0:2",
            "--draft-out",
            str(draft_out),
            "--json-out",
            str(json_out),
        ]
    )

    assert status == 0
    out = capsys.readouterr().out
    assert "Goals dropped: 2, flagged for review: 2" in out
    assert f"dropped goal at 99.5s: {SHORT_GOAL_STOPPAGE_REASON}" in out
    assert f"dropped goal at 1118.0s: {STOPPAGE_TOO_SHORT}" in out
    assert (
        f"flagged goal at 1212.5s: {SHORT_GOAL_STOPPAGE_REASON}, {FINAL_SCORE_MISMATCH_REASON}"
        in out
    )
    assert "removed StoppageStart at 101.0s" in out
    assert f"{FINAL_SCORE_MISMATCH_REASON}: detected 1-2 (tracked-opponent), expected 0-2" in out
    assert _times(json.loads(draft_out.read_text(encoding="utf-8"))) == [
        801.0,
        1212.5,
        1900.0,
        2103.5,
    ]
    summary = json.loads(json_out.read_text(encoding="utf-8"))
    assert len(summary["removedAnchors"]) == 2
    assert summary["goals"][0]["reasons"] == [SHORT_GOAL_STOPPAGE_REASON]


@pytest.mark.skipif(
    not all(p.is_file() for p in (V5_DRAFT, verdicts_path(V5_DEBUG_DIR), FULL_MATCH_TRUTH)),
    reason="local v5 draft, debug artifacts and ground truth are not committed",
)
def test_replay_of_the_local_v5_run_drops_two_false_goals_and_no_real_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft_out, json_out = tmp_path / "v5.json", tmp_path / "summary.json"
    replay_args = [COMMAND, "--draft", str(V5_DRAFT), "--debug-dir", str(V5_DEBUG_DIR)]
    truth_args = ["--labels", str(FULL_MATCH_TRUTH), "--final-score", "5-7"]
    out_args = ["--draft-out", str(draft_out), "--json-out", str(json_out)]

    assert cli_main([*replay_args, *truth_args, *out_args]) == 0

    summary = json.loads(json_out.read_text(encoding="utf-8"))
    assert summary["groundTruth"] == {
        "realGoalsBefore": 12,
        "realGoalsAfter": 12,
        "falseGoalsBefore": 5,
        "falseGoalsAfter": 3,
    }
    replayed = json.loads(draft_out.read_text(encoding="utf-8"))
    assert _times(replayed) == sorted(_times(replayed))
    truth = load_full_match_truth(FULL_MATCH_TRUTH)
    recorded = json.loads(V5_DRAFT.read_text(encoding="utf-8"))
    reports = [
        evaluate_full_match(EvalDraft.model_validate(draft), truth, match_mode=MatchMode.TIME)
        for draft in (recorded, replayed)
    ]
    assert [report.anchors.false_anchors for report in reports] == [7, 5]
