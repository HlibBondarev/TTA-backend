"""Offline isLeadToGoal replays, the draft invariant and the CLI command (#178)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from video_analyzer.cli import main as cli_main
from video_analyzer.debug.models import VerdictsArtifact, verdicts_path
from video_analyzer.eval.goal_link_replay import replay_draft_goal_links, replay_truth_goal_links
from video_analyzer.eval.schema import FullMatchGroundTruth
from video_analyzer.schemas.draft import GOAL_FLAGGED_AS_LEAD_TO_GOAL, DraftEvent
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import WaterPoloProfile

PROFILE = WaterPoloProfile()
COMMAND = "replay-goal-links"
DRAFT_FILE = "draft.json"
LABELS_FILE = "labels.json"
LEAD_KEY = "isLeadToGoal"
TIME_KEY = "videoTimeSec"
PERIOD_KEY = "periodNumber"
_POSITIVE = wp.POSITIVE_EVENT_DEFINITION_IDS

# Coach-verified v3 events of periods 3 and 4: (time, period, short name, definition, cause?).
GT_EVENTS: tuple[tuple[float, int, str, EventDefinitionId, bool], ...] = (
    (1172.0, 3, "SL", wp.SPRINT_LOST, False),
    (1196.0, 3, "ST", wp.STEAL, False),
    (1214.0, 3, "SOG", wp.SHOT_ON_GOAL, False),
    (1286.0, 3, "TO", wp.TURNOVER, False),
    (1305.5, 3, "ST", wp.STEAL, False),
    (1318.0, 3, "PE", wp.PENALTY_EARNED, True),
    (1337.0, 3, "G", wp.GOAL, False),
    (1384.0, 3, "GC", wp.GOAL_CONCEDED, False),
    (1446.0, 3, "G", wp.GOAL, False),
    (1486.0, 3, "ST", wp.STEAL, False),
    (1515.5, 3, "BP", wp.BAD_PASS, False),
    (1600.5, 3, "EE", wp.EXCLUSION_EARNED, False),
    (1660.0, 3, "SOG", wp.SHOT_ON_GOAL, False),
    (1708.5, 3, "G", wp.GOAL, False),
    (1806.0, 4, "SW", wp.SPRINT_WON, False),
    (1824.5, 4, "MS", wp.MISSED_SHOT, False),
    (1853.0, 4, "E", wp.EXCLUSION, True),
    (1872.5, 4, "GC", wp.GOAL_CONCEDED, False),
    (1901.0, 4, "BP", wp.BAD_PASS, False),
    (1931.0, 4, "PB", wp.PLAYER_BEATEN, True),
    (1931.5, 4, "GC", wp.GOAL_CONCEDED, False),
    (1972.0, 4, "SB", wp.SHOT_BLOCKED, False),
    (1989.0, 4, "PB", wp.PLAYER_BEATEN, True),
    (1989.5, 4, "GC", wp.GOAL_CONCEDED, False),
    (2147.0, 4, "EE", wp.EXCLUSION_EARNED, False),
    (2205.0, 4, "TO", wp.TURNOVER, False),
    (2248.0, 4, "ASV", wp.SAVE, False),
    (2268.0, 4, "G", wp.GOAL, False),
)
GT_STOPPAGES: tuple[tuple[float, float, int], ...] = (
    (1338.0, 1363.0, 3),
    (1384.0, 1400.0, 3),
    (1446.0, 1469.0, 3),
    (1709.0, 1735.0, 3),
    (1873.0, 1890.0, 4),
    (1932.0, 1953.0, 4),
    (1989.0, 2004.0, 4),
    (2109.0, 2130.0, 4),
    (2208.0, 2225.0, 4),
    (2267.0, 2299.0, 4),
)
EXPECTED_LINKS = [
    ("PE", 1318.0, "G", 1337.0, 19.0),
    ("E", 1853.0, "GC", 1872.5, 19.5),
    ("PB", 1931.0, "GC", 1931.5, 0.5),
    ("PB", 1989.0, "GC", 1989.5, 0.5),
]


def _truth_payload() -> dict[str, Any]:
    anchors = [
        {PERIOD_KEY: period, "type": kind, TIME_KEY: time_sec}
        for start, end, period in GT_STOPPAGES
        for kind, time_sec in (("StoppageStart", start), ("StoppageEnd", end))
    ]
    return {
        "schemaVersion": "1.0-ground-truth",
        "sportId": str(wp.SPORT_ID),
        "groundTruthEvents": [
            {
                "source": f"gt_{index:02d}",
                TIME_KEY: time_sec,
                PERIOD_KEY: period,
                "eventDefinitionId": str(definition),
                "shortName": name,
                "isPositive": definition in _POSITIVE,
                LEAD_KEY: is_cause,
            }
            for index, (time_sec, period, name, definition, is_cause) in enumerate(GT_EVENTS)
        ],
        "groundTruthTimeAnchors": anchors,
    }


def _draft_event(definition: EventDefinitionId, time_sec: float, flagged: bool) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "eventDefinitionId": str(definition),
        "promptCode": "EVT",
        "eventName": str(definition)[-4:],
        "isPositive": definition in _POSITIVE,
        "isShot": False,
        PERIOD_KEY: 1,
        TIME_KEY: time_sec,
        LEAD_KEY: flagged,
        "eventConfidence": 0.9,
    }


def _v3_like_draft() -> dict[str, Any]:
    """Every goal flagged by Pass 1, plus a flagged exclusion; no real cause in its window."""
    return {
        "timeAnchors": [
            {PERIOD_KEY: 1, "type": "PeriodStart", TIME_KEY: 10.0},
            {PERIOD_KEY: 1, "type": "StoppageStart", TIME_KEY: 60.0},
            {PERIOD_KEY: 1, "type": "StoppageEnd", TIME_KEY: 80.0},
            {PERIOD_KEY: 1, "type": "PeriodEnd", TIME_KEY: 500.0},
        ],
        "events": [
            _draft_event(wp.STEAL, 50.0, flagged=False),
            _draft_event(wp.GOAL, 55.0, flagged=True),
            _draft_event(wp.EXCLUSION, 100.0, flagged=True),
            _draft_event(wp.GOAL_CONCEDED, 200.0, flagged=True),
        ],
    }


# ----------------------------------------------------------------------------- replays


def test_ground_truth_replay_reproduces_exactly_the_four_coach_links() -> None:
    truth = FullMatchGroundTruth.model_validate(_truth_payload())

    replay = replay_truth_goal_links(truth, PROFILE)

    links = [
        (link.cause_name, link.cause_sec, link.goal_name, link.goal_sec, link.active_sec)
        for link in replay.links
    ]
    assert links == EXPECTED_LINKS
    assert replay.precision.value == pytest.approx(1.0)
    assert replay.recall.value == pytest.approx(1.0)
    assert replay.missed_causes == []


def test_ground_truth_replay_reports_a_missed_cause() -> None:
    payload = _truth_payload()
    # The 1989.0 stoppage now starts 2.5 s before its goal: it is no longer the goal's own
    # stoppage, so it intervenes and the live-play link is dropped.
    for anchor in payload["groundTruthTimeAnchors"]:
        if anchor[TIME_KEY] == 1989.0:
            anchor[TIME_KEY] = 1987.0
    for event in payload["groundTruthEvents"]:
        if event[TIME_KEY] == 1989.0:
            event[TIME_KEY] = 1986.0
    truth = FullMatchGroundTruth.model_validate(payload)

    replay = replay_truth_goal_links(truth, PROFILE)

    assert replay.recall.numerator == 3
    assert replay.missed_causes == [(1986.0, "PB")]
    assert replay.to_dict()["missedCauses"] == [{"causeSec": 1986.0, "causeName": "PB"}]


def test_draft_replay_clears_every_goal_flag_and_relinks_deterministically() -> None:
    draft = _v3_like_draft()

    replay = replay_draft_goal_links(draft, PROFILE)

    flags = [item[LEAD_KEY] for item in replay.draft["events"]]
    assert flags == [True, False, False, False]
    assert replay.flagged_before == 3
    assert replay.flagged_on_goals_before == 2
    assert replay.flagged_after == 1
    assert replay.flagged_on_goals_after == 0
    assert draft["events"][1][LEAD_KEY] is True  # the input is left unchanged


def test_draft_replay_rejects_a_non_draft_payload() -> None:
    with pytest.raises(ValueError, match="JSON object"):
        replay_draft_goal_links([], PROFILE)  # type: ignore[arg-type]


def _single_period_truth(events: list[dict[str, Any]]) -> FullMatchGroundTruth:
    return FullMatchGroundTruth.model_validate(
        {
            "schemaVersion": "1.0-ground-truth",
            "groundTruthEvents": [
                {"source": f"e{index}", PERIOD_KEY: 1, **event}
                for index, event in enumerate(events)
            ],
        }
    )


def test_ground_truth_replay_resolves_missing_polarity_from_the_profile() -> None:
    truth = _single_period_truth(
        [
            {TIME_KEY: 100.0, "eventDefinitionId": str(wp.STEAL), LEAD_KEY: True},
            {TIME_KEY: 102.0, "eventDefinitionId": str(wp.PLAYER_BEATEN)},
            {TIME_KEY: 104.0, "eventDefinitionId": str(wp.GOAL)},
        ]
    )

    replay = replay_truth_goal_links(truth, PROFILE)

    assert [(link.cause_sec, link.goal_sec) for link in replay.links] == [(100.0, 104.0)]
    assert replay.precision.value == pytest.approx(1.0)
    assert replay.unknown_polarity == 0


def test_ground_truth_replay_keeps_explicit_polarity_and_skips_unknown_polarity() -> None:
    unknown = "00000000-0000-0000-0000-000000000001"
    truth = _single_period_truth(
        [
            # Explicit False wins over the profile, so the steal cannot cause a scored goal.
            {TIME_KEY: 100.0, "eventDefinitionId": str(wp.STEAL), "isPositive": False},
            {TIME_KEY: 101.0, "eventDefinitionId": unknown, LEAD_KEY: True},
            {TIME_KEY: 104.0, "eventDefinitionId": str(wp.GOAL), "isPositive": True},
        ]
    )

    replay = replay_truth_goal_links(truth, PROFILE)

    assert replay.links == []
    assert replay.unknown_polarity == 1
    assert replay.missed_causes == [(101.0, unknown)]


def _trailing_start_draft() -> dict[str, Any]:
    """A steal, then an open (trailing) StoppageStart, then the goal 5 s after the steal."""
    return {
        "timeAnchors": [
            {PERIOD_KEY: 1, "type": "PeriodStart", TIME_KEY: 10.0},
            {PERIOD_KEY: 1, "type": "StoppageStart", TIME_KEY: 42.0},
        ],
        "events": [
            _draft_event(wp.STEAL, 40.0, flagged=False),
            _draft_event(wp.GOAL, 45.0, flagged=False),
        ],
    }


def _verdicts(*records: dict[str, Any]) -> VerdictsArtifact:
    return VerdictsArtifact(job_id=uuid4(), verifier_enabled=True, verdicts=list(records))


def _anchor_verdict(time_sec: float, verdict: str = "keep", **overrides: Any) -> dict[str, Any]:
    return {
        "item_id": 1,
        "item_kind": "anchor",
        "video_time_sec": time_sec,
        "period_number": 1,
        "label": "StoppageStart",
        "clip_start_sec": time_sec - 2.0,
        "clip_end_sec": time_sec + 2.0,
        "fps": 2,
        "status": "verdict",
        "verdict": verdict,
        "survived": True,
        **overrides,
    }


def test_draft_replay_treats_a_trailing_start_without_verdicts_as_unverified() -> None:
    replay = replay_draft_goal_links(_trailing_start_draft(), PROFILE)

    assert [item[LEAD_KEY] for item in replay.draft["events"]] == [True, False]


def test_draft_replay_counts_a_verified_trailing_start_as_a_stoppage() -> None:
    verdicts = _verdicts(_anchor_verdict(42.0))

    replay = replay_draft_goal_links(_trailing_start_draft(), PROFILE, verdicts)

    assert [item[LEAD_KEY] for item in replay.draft["events"]] == [False, False]


@pytest.mark.parametrize(
    "record",
    [
        _anchor_verdict(42.0, verdict="relabel"),
        _anchor_verdict(42.0, status="missing", verdict=None),
        _anchor_verdict(42.0, label="StoppageEnd"),
        _anchor_verdict(43.0),
    ],
)
def test_draft_replay_needs_a_matching_keep_verdict(record: dict[str, Any]) -> None:
    replay = replay_draft_goal_links(_trailing_start_draft(), PROFILE, _verdicts(record))

    assert replay.draft["events"][0][LEAD_KEY] is True


# ----------------------------------------------------------------------------- draft invariant


def _draft_model(definition: EventDefinitionId, flagged: bool) -> DraftEvent:
    return DraftEvent(
        id=uuid4(),
        event_definition_id=definition,
        prompt_code="EVT",
        event_name="event",
        is_positive=True,
        is_shot=False,
        period_number=1,
        video_time_sec=1.0,
        event_timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        is_lead_to_goal=flagged,
        event_confidence=0.9,
    )


@pytest.mark.parametrize("goal_id", [wp.GOAL, wp.GOAL_CONCEDED])
def test_draft_rejects_a_goal_flagged_as_lead_to_goal(goal_id: EventDefinitionId) -> None:
    with pytest.raises(ValidationError, match=GOAL_FLAGGED_AS_LEAD_TO_GOAL):
        _draft_model(goal_id, flagged=True)


def test_draft_accepts_unflagged_goals_and_flagged_causes() -> None:
    assert _draft_model(wp.GOAL, flagged=False).is_lead_to_goal is False
    assert _draft_model(wp.STEAL, flagged=True).is_lead_to_goal is True


# ----------------------------------------------------------------------------- CLI


def _write_verdicts(debug_dir: Path, artifact: VerdictsArtifact) -> None:
    path = verdicts_path(debug_dir)
    path.parent.mkdir(parents=True)
    _write(path, artifact.model_dump(mode="json", by_alias=True))


def test_cli_reads_stoppage_verification_from_the_debug_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _trailing_start_draft())
    debug_dir = tmp_path / "debug"
    _write_verdicts(debug_dir, _verdicts(_anchor_verdict(42.0)))

    status = cli_main([COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir)])

    assert status == 0
    assert "Draft isLeadToGoal: 0 -> 0" in capsys.readouterr().out


def test_cli_notes_a_debug_dir_without_verdicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _trailing_start_draft())
    debug_dir = tmp_path / "debug"
    debug_dir.mkdir()

    assert cli_main([COMMAND, "--draft", str(draft), "--debug-dir", str(debug_dir)]) == 0
    captured = capsys.readouterr()
    assert "Draft isLeadToGoal: 0 -> 1" in captured.out
    assert "no verifier verdicts" in captured.err


def test_cli_rejects_a_missing_debug_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _trailing_start_draft())

    assert cli_main([COMMAND, "--draft", str(draft), "--debug-dir", str(tmp_path / "x")]) == 2
    assert "cannot replay the goal links" in capsys.readouterr().err


def _write(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_cli_replays_draft_and_ground_truth(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _write(tmp_path / DRAFT_FILE, _v3_like_draft())
    labels = _write(tmp_path / LABELS_FILE, _truth_payload())
    draft_out, json_out = tmp_path / "relinked.json", tmp_path / "summary.json"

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
    output = capsys.readouterr().out
    assert "Draft isLeadToGoal: 3 -> 1 (on goals 2 -> 0)" in output
    assert "Ground truth precision: 100.0% (4/4)" in output
    summary = json.loads(json_out.read_text(encoding="utf-8"))
    assert summary["groundTruth"]["recall"] == pytest.approx(1.0)
    assert summary["draft"]["flaggedOnGoalsAfter"] == 0
    relinked = json.loads(draft_out.read_text(encoding="utf-8"))
    assert [item[LEAD_KEY] for item in relinked["events"]] == [True, False, False, False]


def test_cli_replays_ground_truth_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    labels = _write(tmp_path / LABELS_FILE, _truth_payload())

    assert cli_main([COMMAND, "--labels", str(labels)]) == 0
    assert "Ground truth recall:    100.0% (4/4)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ([], "needs --draft, --labels or both"),
        (["--draft-out", "x.json", "--labels", LABELS_FILE], "--draft-out needs --draft"),
        (["--labels", "missing.json"], "input file not found"),
        (
            ["--draft", DRAFT_FILE, "--draft-out", "same.json", "--json-out", "same.json"],
            "must be different files",
        ),
    ],
)
def test_cli_rejects_invalid_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    message: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / DRAFT_FILE, _v3_like_draft())
    _write(tmp_path / LABELS_FILE, _truth_payload())

    assert cli_main([COMMAND, *extra]) == 2
    assert message in capsys.readouterr().err


def test_cli_reports_a_malformed_draft(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    draft = _write(tmp_path / DRAFT_FILE, {"events": "not-a-list"})

    assert cli_main([COMMAND, "--draft", str(draft)]) == 2
    assert "cannot replay the goal links" in capsys.readouterr().err
