"""Offline replay of the near-duplicate suppression on a draft (#203)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from video_analyzer.cli import main as cli_main
from video_analyzer.debug.models import (
    MergedCandidateRecord,
    MergedCandidatesArtifact,
    StagesArtifact,
    merged_candidates_path,
    stages_path,
)
from video_analyzer.eval.duplicate_replay import (
    SIDE_SOURCE_DRAFT,
    SIDE_SOURCE_HINT,
    SIDE_SOURCE_NONE,
    artifact_conflict_groups,
    artifact_goal_sides,
    replay_duplicates,
)
from video_analyzer.eval.orientation_replay import hinted_orientation
from video_analyzer.eval.period_replay import draft_event_candidate
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import WaterPoloProfile
from video_analyzer.verifier.duplicate_suppression import DUPLICATE_SUPPRESSED
from video_analyzer.verifier.models import GOAL_CAUSE_BACKTRACKED_REASON

PROFILE = WaterPoloProfile()
COMMAND = "replay-duplicates"
JOB_ID = "7e43a49d-60ca-4c35-9524-13a52926a619"


def _event(
    definition: UUID,
    time_sec: float,
    zone: str | None,
    confidence: float = 0.9,
    period: int = 1,
    reasons: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "eventDefinitionId": str(definition),
        "promptCode": "EVT",
        "eventName": "Event",
        "isPositive": True,
        "videoTimeSec": time_sec,
        "periodNumber": period,
        "poolZoneHint": zone,
        "eventConfidence": confidence,
        "needsReview": False,
        "reviewReasons": reasons or [],
    }


def _draft() -> dict[str, Any]:
    """A v4-like draft: period 1 defends left, period 3 defends right."""
    return {
        "events": [
            _event(wp.MISSED_SHOT, 210.0, "opponent_goal_area", confidence=0.85),  # e1
            _event(wp.MISSED_SHOT, 211.0, "right_goal_area"),  # e2 keeps
            _event(wp.SAVE, 1586.5, "right_goal", period=3),  # e3 keeps (earlier)
            _event(wp.SAVE, 1587.5, "right_goal", period=3),  # e4
            _event(wp.SAVE, 1600.0, "right_goal", period=3),  # e5
            _event(wp.STEAL, 1601.0, "right_goal", period=3),  # e6: rebound steal
        ],
        "timeAnchors": [],
        "diagnostics": {
            "warnings": ["existing warning"],
            "orientation": {"defendedSideByPeriod": {"1": "left", "3": "right"}},
        },
    }


def _ids(draft: dict[str, Any]) -> list[str]:
    return [item["id"] for item in draft["events"]]


def test_replay_removes_one_event_per_duplicate_pair() -> None:
    draft = _draft()
    before = copy.deepcopy(draft)

    replay = replay_duplicates(draft, PROFILE)

    events = draft["events"]
    assert _ids(replay.draft) == [events[i]["id"] for i in (1, 2, 4, 5)]
    assert [(item.removed_index, item.kept_index) for item in replay.duplicates] == [
        (1, 2),
        (4, 3),
    ]
    assert replay.side_source == SIDE_SOURCE_DRAFT
    assert (replay.events_before, replay.events_after) == (6, 4)
    assert draft == before


def test_replay_logs_each_suppression_in_the_draft_diagnostics() -> None:
    draft = _draft()

    warnings = replay_duplicates(draft, PROFILE).draft["diagnostics"]["warnings"]

    assert warnings[0] == "existing warning"
    assert [w.startswith(DUPLICATE_SUPPRESSED) for w in warnings[1:]] == [True, True]
    assert f"id {draft['events'][1]['id']}" in warnings[1]


def test_without_draft_sides_a_relative_zone_never_merges_with_an_absolute_one() -> None:
    draft = _draft()
    del draft["diagnostics"]["orientation"]

    replay = replay_duplicates(draft, PROFILE)

    assert replay.side_source == SIDE_SOURCE_NONE
    assert [item.removed_index for item in replay.duplicates] == [4]


def test_an_explicit_period1_side_overrides_the_draft_sides() -> None:
    draft = _draft()
    draft["diagnostics"]["orientation"]["defendedSideByPeriod"]["1"] = "right"

    replay = replay_duplicates(draft, PROFILE, orientation=hinted_orientation(PROFILE, "left"))

    assert replay.side_source == SIDE_SOURCE_HINT
    assert [item.removed_index for item in replay.duplicates] == [1, 4]


def test_conflict_groups_let_a_close_save_and_steal_collapse() -> None:
    draft = _draft()
    draft["events"][5]["videoTimeSec"] = 1600.25
    draft["events"][5]["eventConfidence"] = 0.8
    group = [UUID(draft["events"][4]["id"]), UUID(draft["events"][5]["id"]), uuid4()]

    replay = replay_duplicates(draft, PROFILE, conflict_groups=[group])

    assert replay.conflict_groups == 1
    assert [item.removed_index for item in replay.duplicates] == [1, 4, 6]


def test_back_tracked_events_are_not_replayed() -> None:
    draft = _draft()
    draft["events"][0]["reviewReasons"] = [GOAL_CAUSE_BACKTRACKED_REASON]

    replay = replay_duplicates(draft, PROFILE)

    assert [item.removed_index for item in replay.duplicates] == [4]


def test_rebuilt_candidates_keep_the_draft_event_id() -> None:
    item = _draft()["events"][0]

    assert str(draft_event_candidate(item).event_id) == item["id"]


@pytest.mark.parametrize("bad_id", [None, "e01"])
def test_rebuilt_candidates_get_a_fresh_id_when_the_draft_id_is_not_a_uuid(bad_id) -> None:
    item = {**_draft()["events"][0], "id": bad_id}

    assert isinstance(draft_event_candidate(item).event_id, UUID)


def test_artifact_conflict_groups_map_candidate_ids_to_draft_event_ids() -> None:
    first, second = uuid4(), uuid4()
    merged = MergedCandidatesArtifact(
        job_id=JOB_ID, raw_event_count=3, conflict_groups=[["cand001", "cand002", "cand003"]]
    )
    stages = StagesArtifact(job_id=JOB_ID, draft_event_ids={"cand001": first, "cand002": second})

    assert artifact_conflict_groups(merged, stages) == [[first, second]]
    assert artifact_conflict_groups(None, stages) == []
    assert artifact_conflict_groups(merged, None) == []


def _two_steals_at_opposite_goals() -> dict[str, Any]:
    """Two center-zone steals 0.5 s apart; only Pass 1's goal sides tell them apart."""
    draft = _draft()
    draft["events"] = [
        _event(wp.STEAL, 100.0, "center"),
        _event(wp.STEAL, 100.5, "center"),
    ]
    return draft


def test_restored_observed_goal_sides_keep_events_at_opposite_goals() -> None:
    draft = _two_steals_at_opposite_goals()
    first, second = (UUID(item["id"]) for item in draft["events"])

    replay = replay_duplicates(draft, PROFILE, goal_sides={first: "left", second: "right"})

    assert replay.duplicates == []
    assert replay.goal_sides_restored == 2
    assert replay.to_dict()["goalSidesRestored"] == 2


def test_without_observed_goal_sides_the_replay_reports_the_limitation() -> None:
    replay = replay_duplicates(_two_steals_at_opposite_goals(), PROFILE)

    assert len(replay.duplicates) == 1
    assert replay.goal_sides_restored is None
    assert any("observed goal sides unavailable" in line for line in replay.render_lines())


def _record(candidate_id: str, goal_side: str | None) -> MergedCandidateRecord:
    return MergedCandidateRecord(
        candidate_id=candidate_id,
        video_time_sec=100.0,
        period_number=1,
        event_definition_id=wp.STEAL,
        prompt_code="EVT",
        acting_team="tracked",
        tracked_attack_direction="unknown",
        goal_side=goal_side,
        confidence=0.9,
        needs_review=False,
    )


def test_artifact_goal_sides_map_candidate_sides_to_draft_event_ids() -> None:
    first, second = uuid4(), uuid4()
    merged = MergedCandidatesArtifact(
        job_id=JOB_ID,
        raw_event_count=3,
        candidates=[_record("cand001", "left"), _record("cand002", None), _record("x", "right")],
    )
    stages = StagesArtifact(job_id=JOB_ID, draft_event_ids={"cand001": first, "cand002": second})

    assert artifact_goal_sides(merged, stages) == {first: "left"}
    assert artifact_goal_sides(None, stages) is None
    assert artifact_goal_sides(merged, None) is None


def test_replay_rejects_a_payload_that_is_not_a_draft() -> None:
    with pytest.raises(ValueError, match="events"):
        replay_duplicates({"events": "nope"}, PROFILE)


# ------------------------------------------------------------------ CLI


def _write(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_cli_writes_the_suppressed_draft_and_the_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _write(tmp_path / "draft.json", _draft())
    out, summary = tmp_path / "out.json", tmp_path / "summary.json"

    status = cli_main(
        [COMMAND, "--draft", str(draft), "--draft-out", str(out), "--json-out", str(summary)]
    )

    assert status == 0
    assert "Events: 6 -> 4" in capsys.readouterr().out
    assert len(json.loads(out.read_text(encoding="utf-8"))["events"]) == 4
    report = json.loads(summary.read_text(encoding="utf-8"))
    assert [row["removedIndex"] for row in report["suppressed"]] == [1, 4]


def test_cli_reads_the_conflict_groups_from_the_debug_dir(tmp_path: Path) -> None:
    payload = _draft()
    payload["events"][5]["videoTimeSec"] = 1600.25
    payload["events"][5]["eventConfidence"] = 0.8
    draft = _write(tmp_path / "draft.json", payload)
    debug_dir = tmp_path / "debug"
    links = {"cand005": payload["events"][4]["id"], "cand006": payload["events"][5]["id"]}
    merged = MergedCandidatesArtifact(
        job_id=JOB_ID, raw_event_count=6, conflict_groups=[["cand005", "cand006"]]
    )
    stages = StagesArtifact(job_id=JOB_ID, draft_event_ids=links)
    _write(merged_candidates_path(debug_dir), merged.model_dump(mode="json", by_alias=True))
    _write(stages_path(debug_dir), stages.model_dump(mode="json", by_alias=True))
    summary = tmp_path / "summary.json"

    status = cli_main(
        [
            COMMAND,
            "--draft",
            str(draft),
            "--draft-out",
            str(tmp_path / "out.json"),
            "--debug-dir",
            str(debug_dir),
            "--json-out",
            str(summary),
        ]
    )

    assert status == 0
    report = json.loads(summary.read_text(encoding="utf-8"))
    assert report["conflictGroups"] == 1
    assert [row["removedIndex"] for row in report["suppressed"]] == [1, 4, 6]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--debug-dir", "missing-dir"], "debug directory not found"),
        (["--json-out", "OUT"], "must be different files"),
    ],
)
def test_cli_rejects_bad_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str], message: str
) -> None:
    draft = _write(tmp_path / "draft.json", _draft())
    out = str(tmp_path / "out.json")
    args = [str(tmp_path / value) if value == "missing-dir" else value for value in extra]
    args = [out if value == "OUT" else value for value in args]

    assert cli_main([COMMAND, "--draft", str(draft), "--draft-out", out, *args]) == 2
    assert message in capsys.readouterr().err


def test_cli_reports_an_unreadable_draft_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    draft = _write(tmp_path / "draft.json", _draft())

    def _denied(*args: Any, **kwargs: Any) -> str:
        raise PermissionError("access denied")

    monkeypatch.setattr(Path, "read_text", _denied)

    status = cli_main([COMMAND, "--draft", str(draft), "--draft-out", str(tmp_path / "o.json")])

    assert status == 2
    assert "cannot replay the duplicate suppression: access denied" in capsys.readouterr().err


def test_cli_never_overwrites_the_input_draft(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _write(tmp_path / "draft.json", _draft())
    original = draft.read_text(encoding="utf-8")

    assert cli_main([COMMAND, "--draft", str(draft), "--draft-out", str(draft)]) == 2
    assert draft.read_text(encoding="utf-8") == original
