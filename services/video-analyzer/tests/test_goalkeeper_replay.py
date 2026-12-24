"""Offline ``replay-goalkeepers`` on v3-shaped drafts (#180)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from tests.support import (
    SAMPLE_SNAPSHOT_PATH,
    load_sample_snapshot,
    make_context,
    with_penalty_duration,
)
from video_analyzer.cli import main as cli_main
from video_analyzer.eval.goalkeeper_replay import GoalkeeperReplay, replay_goalkeepers
from video_analyzer.eval.schema import FullMatchGroundTruth
from video_analyzer.pass2.failure_reasons import REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS
from video_analyzer.schemas.request import LineupEntry
from video_analyzer.sport import WaterPoloProfile
from video_analyzer.sport import water_polo_ids as wp

PROFILE = WaterPoloProfile()
_MULTIPLE = "MULTIPLE_GOALKEEPERS_IN_LINEUP"
_ASSUMED = "STARTING_GOALKEEPER_ASSUMED"
_MAPPED = "mapped"
_TIME = "time"
_RELABELLED = "relabelled"


def _lineup(caps: list[int] | None = None) -> list[LineupEntry]:
    lineup = load_sample_snapshot().lineup
    if caps is None:
        return lineup
    by_cap = {entry.number: entry for entry in lineup}
    return [by_cap[cap] for cap in caps]


def _cap_id(cap: int) -> str:
    return str(next(entry.id for entry in _lineup() if entry.number == cap))


def _event(
    definition: UUID,
    time_sec: float,
    *,
    name: str,
    positive: bool,
    confirmed_cap: int | None = None,
    caps: tuple[int, ...] = (),
    reasons: tuple[str, ...] = (),
    period: int = 1,
) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "eventDefinitionId": str(definition),
        "eventName": name,
        "isPositive": positive,
        "isShot": False,
        "periodNumber": period,
        "videoTimeSec": time_sec,
        "matchLineupId": _cap_id(confirmed_cap) if confirmed_cap is not None else None,
        "resolvedCapNumber": confirmed_cap,
        "candidateLineupIds": [
            {"matchLineupId": _cap_id(cap), "capNumber": cap, "score": 0.5, "reason": "x"}
            for cap in caps
        ],
        "needsReview": confirmed_cap is None,
        "reviewReasons": list(reasons),
        "eventConfidence": 0.9,
    }


def v3_like_draft() -> dict[str, Any]:
    """Oriented v3 rows: e09, e20 (#7), e35, e50, e59 (#10), e60 and a field-player Steal."""
    events = [
        _event(wp.STEAL, 100.0, name="Steal", positive=True, confirmed_cap=7, caps=(7,)),
        _event(
            wp.GOAL_CONCEDED,
            229.0,
            name="Goal",
            positive=False,
            reasons=("LOW_CAP_CONFIDENCE", "ORIENTATION_POLARITY_REPAIRED"),
        ),
        _event(wp.GOAL_CONCEDED, 802.0, name="Goal", positive=False, confirmed_cap=7, caps=(7,)),
        _event(
            wp.GOAL_CONCEDED,
            1445.0,
            name="Goal",
            positive=False,
            caps=(1, 13, 2, 3, 4),
            reasons=("NO_PLAYER_TRACKLET_MATCHED",),
        ),
        _event(
            wp.EXCLUSION,
            1873.5,
            name="Exclusion",
            positive=False,
            caps=(1, 2, 3, 4, 5),
            reasons=("LOW_CAP_CONFIDENCE",),
        ),
        _event(wp.SAVE, 2188.5, name="Save", positive=True, confirmed_cap=10, caps=(10,)),
        _event(wp.SHOT_ON_GOAL, 2248.0, name="Shot on Goal", positive=True, caps=(1,)),
    ]
    return {"events": events, "timeAnchors": []}


# GT time, definition, short name, draft row it is mapped to (0-based).
_LABELS: list[tuple[float, UUID, str, int]] = [
    (228.0, wp.GOAL_CONCEDED, "GC", 1),
    (802.0, wp.GOAL_CONCEDED, "GC", 2),
    (1384.0, wp.GOAL_CONCEDED, "GC", 3),
    (1872.5, wp.GOAL_CONCEDED, "GC", 4),
    (2188.5, wp.SAVE, "ASV", 5),
    (2248.0, wp.SAVE, "ASV", 6),
]


def v3_like_truth(draft: dict[str, Any]) -> FullMatchGroundTruth:
    events = draft["events"]
    return FullMatchGroundTruth.model_validate(
        {
            "schemaVersion": "1.0-ground-truth",
            "groundTruthEvents": [
                {
                    "source": f"v3_row_{row + 1:02d}_e{row + 1:02d}",
                    "videoTimeSec": time_sec,
                    "eventDefinitionId": str(definition),
                    "shortName": short,
                    "capNumber": 1,
                }
                for time_sec, definition, short, row in _LABELS
            ],
            "v3ModelComparisons": [
                {
                    "row": row + 1,
                    "debugId": f"e{row + 1:02d}",
                    "draftEventId": events[row]["id"],
                    "groundTruth": {
                        "isFalsePositive": False,
                        "videoTimeSec": time_sec,
                        "eventDefinitionId": str(definition),
                        "capNumber": 1,
                    },
                }
                for time_sec, definition, _, row in _LABELS
            ],
        }
    )


def _replay(
    starting_cap: int | None = 1, caps: list[int] | None = None, draft: dict | None = None
) -> GoalkeeperReplay:
    draft = draft if draft is not None else v3_like_draft()
    return replay_goalkeepers(
        draft, _lineup(caps), PROFILE, starting_cap, truth=v3_like_truth(draft)
    )


def _row_caps(replay: GoalkeeperReplay) -> list[tuple[int, ...]]:
    return [row.caps_after for row in replay.rows]


# ------------------------------------------------------------------- rows


def test_every_goalkeeper_row_gets_goalkeeper_only_candidates_and_review() -> None:
    replay = _replay()

    assert [row.event_index for row in replay.rows] == [2, 3, 4, 6]
    assert _row_caps(replay) == [(1, 13)] * 4
    assert replay.goalkeeper_only is True
    assert replay.all_in_review is True
    assert {row.reason_code for row in replay.rows} == {_ASSUMED}
    assert [row.resolved_cap_after for row in replay.rows] == [1] * 4
    assert [row.event_index for row in replay.resolved_to_starting_goalkeeper] == [2, 3, 4, 6]


def test_without_hint_every_goalkeeper_row_stays_unresolved() -> None:
    replay = _replay(starting_cap=None)

    assert {row.reason_code for row in replay.rows} == {_MULTIPLE}
    assert {row.resolved_cap_after for row in replay.rows} == {None}
    assert replay.resolved_to_starting_goalkeeper == []


def test_field_player_auto_confirms_e20_and_e59_move_to_the_hinted_goalkeeper() -> None:
    replay = _replay()
    items = replay.draft["events"]

    assert [row.event_index for row in replay.field_player_auto_confirms_before] == [3, 6]
    assert items[2]["matchLineupId"] == items[5]["matchLineupId"]
    assert items[2]["resolvedCapNumber"] == 1
    assert items[5]["resolvedCapNumber"] == 1
    assert items[2]["needsReview"] is True
    assert items[5]["needsReview"] is True


def test_non_goalkeeper_rows_are_left_untouched() -> None:
    draft = v3_like_draft()
    replay = _replay(draft=draft)

    for position in (0, 4, 6):
        assert replay.draft["events"][position] == draft["events"][position]


def test_pass2_actor_reasons_are_replaced_and_event_reasons_kept() -> None:
    items = _replay().draft["events"]

    assert items[1]["reviewReasons"] == ["ORIENTATION_POLARITY_REPAIRED", _ASSUMED, _MULTIPLE]
    assert items[3]["reviewReasons"] == [_ASSUMED, _MULTIPLE]
    assert items[1]["capConfidence"] is None


def test_input_draft_is_not_mutated() -> None:
    draft = v3_like_draft()
    before = copy.deepcopy(draft)

    _replay(draft=draft)

    assert draft == before


# ---------------------------------------------------------------- scoring


def test_starting_cap_1_ranks_the_label_first_except_relabelled_rows() -> None:
    replay = _replay(starting_cap=1)

    assert replay.ranked_first(_MAPPED).numerator == 4
    assert replay.ranked_first(_MAPPED).denominator == 6
    assert replay.ranked_first(_MAPPED, "GC").numerator == 3
    assert replay.ranked_first(_MAPPED, "ASV").numerator == 1
    outcomes = {item.label_time_sec: item.outcome for item in replay.labels[_MAPPED]}
    assert outcomes[1872.5] == _RELABELLED
    assert outcomes[2248.0] == _RELABELLED


def test_time_mode_misses_the_label_whose_row_is_61_seconds_off() -> None:
    replay = _replay(starting_cap=1)
    outcomes = {item.label_time_sec: item.outcome for item in replay.labels[_TIME]}

    assert replay.ranked_first(_TIME).numerator == 3
    assert outcomes[1384.0] == "missing"


def test_starting_cap_13_ranks_13_first_so_cap_1_labels_rank_lower() -> None:
    replay = _replay(starting_cap=13)
    outcomes = [item.outcome for item in replay.labels[_MAPPED]]

    assert _row_caps(replay) == [(13, 1)] * 4
    assert replay.ranked_first(_MAPPED).numerator == 0
    assert outcomes.count("ranked_lower") == 4


def test_without_hint_the_lineup_order_decides_the_ranking() -> None:
    replay = _replay(starting_cap=None, caps=[13, 2, 1, 7])

    assert _row_caps(replay) == [(13, 1)] * 4
    assert replay.ranked_first(_MAPPED).numerator == 0


def test_mapped_mode_is_skipped_when_the_draft_lost_the_mapped_ids() -> None:
    draft = v3_like_draft()
    truth = v3_like_truth(draft)
    for item in draft["events"]:
        item["id"] = str(uuid4())

    replay = replay_goalkeepers(draft, _lineup(), PROFILE, 1, truth=truth)

    assert list(replay.labels) == [_TIME]


# ---------------------------------------------------- single goalkeeper


def _single_goalkeeper_draft(stoppage: tuple[float, float] | None) -> dict[str, Any]:
    exclusion = _event(wp.EXCLUSION, 30.0, name="Exclusion", positive=False, confirmed_cap=1)
    save = _event(wp.SAVE, 60.0, name="Save", positive=True, caps=(1, 13))
    anchors = []
    if stoppage is not None:
        anchors = [
            {"type": "StoppageStart", "videoTimeSec": stoppage[0], "periodNumber": 1},
            {"type": "StoppageEnd", "videoTimeSec": stoppage[1], "periodNumber": 1},
        ]
    return {"events": [exclusion, save], "timeAnchors": anchors}


def test_single_goalkeeper_is_confirmed_once_its_exclusion_is_30_active_seconds_old() -> None:
    replay = replay_goalkeepers(_single_goalkeeper_draft(None), _lineup([1, 7]), PROFILE)
    save = replay.draft["events"][1]

    assert save["resolvedCapNumber"] == 1
    assert save["needsReview"] is False
    assert replay.rows[0].reason_code is None


@pytest.mark.parametrize(
    ("extra_reason", "expected"),
    [
        (None, "GOALKEEPER_RECENTLY_EXCLUDED"),
        ("LOW_EVENT_CONFIDENCE", "GOALKEEPER_RECENTLY_EXCLUDED"),
        ("LOW_CAP_CONFIDENCE", None),
        ("OCR_CAP_COLOR_RETRY", None),
    ],
)
def test_exclusion_held_by_the_non_possession_gate_still_guards_the_goalkeeper(
    extra_reason: str | None, expected: str | None
) -> None:
    draft = _single_goalkeeper_draft(None)
    reasons = (REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS, *([extra_reason] if extra_reason else []))
    draft["events"][0] = _event(
        wp.EXCLUSION, 50.0, name="Exclusion", positive=False, caps=(1, 7), reasons=reasons
    )

    replay = replay_goalkeepers(draft, _lineup([1, 7]), PROFILE)

    assert replay.rows[0].reason_code == expected
    assert replay.draft["events"][0] == draft["events"][0]


def test_single_goalkeeper_review_when_a_stoppage_shrinks_the_active_gap() -> None:
    draft = _single_goalkeeper_draft((35.0, 50.0))

    replay = replay_goalkeepers(draft, _lineup([1, 7]), PROFILE)

    assert replay.rows[0].reason_code == "GOALKEEPER_RECENTLY_EXCLUDED"
    assert replay.draft["events"][1]["matchLineupId"] is None


# The save comes 20 s of active play after the exclusion of the only goalkeeper.
_EXCLUSION_DURATIONS = pytest.mark.parametrize(
    ("exclusion_sec", "expected"),
    [(22, "GOALKEEPER_RECENTLY_EXCLUDED"), (15, None), (None, None)],
    ids=["longer", "shorter", "default"],
)


@_EXCLUSION_DURATIONS
def test_the_event_catalog_tells_how_long_an_exclusion_lasts(
    exclusion_sec: int | None, expected: str | None
) -> None:
    snapshot = with_penalty_duration(load_sample_snapshot(), exclusion_sec)
    draft = _single_goalkeeper_draft(None)
    draft["events"][0]["videoTimeSec"] = 40.0

    replay = replay_goalkeepers(
        draft, _lineup([1, 7]), PROFILE, event_catalog=make_context(snapshot).event_catalog
    )

    assert replay.rows[0].reason_code == expected


@_EXCLUSION_DURATIONS
def test_cli_reads_the_exclusion_duration_from_the_snapshot(
    tmp_path: Path, exclusion_sec: int | None, expected: str | None
) -> None:
    snapshot = with_penalty_duration(load_sample_snapshot(), exclusion_sec)
    snapshot = snapshot.model_copy(update={"lineup": _lineup([1, 7])})
    draft = _single_goalkeeper_draft(None)
    draft["events"][0]["videoTimeSec"] = 40.0
    draft_path, snapshot_path = tmp_path / "draft.json", tmp_path / "snapshot.json"
    draft_path.write_text(json.dumps(draft), encoding="utf-8")
    snapshot_path.write_text(snapshot.model_dump_json(by_alias=True), encoding="utf-8")
    json_out = tmp_path / "summary.json"

    code = cli_main(
        ["replay-goalkeepers", "--draft", str(draft_path), "--snapshot", str(snapshot_path)]
        + ["--json-out", str(json_out)]
    )

    assert code == 0
    rows = json.loads(json_out.read_text(encoding="utf-8"))["rows"]
    assert [row["reasonCode"] for row in rows] == [expected]


def _stale_save_draft(*event_reasons: str) -> dict[str, Any]:
    """A save replayed earlier against a two-goalkeeper lineup, with its stale reasons."""
    reasons = (*event_reasons, "MULTIPLE_GOALKEEPERS_IN_LINEUP", "NO_GOALKEEPER_IN_LINEUP")
    save = _event(wp.SAVE, 60.0, name="Save", positive=True, caps=(1, 13), reasons=reasons)
    stale_exclusion = _event(wp.SAVE, 90.0, name="Save", positive=True, caps=(1,))
    stale_exclusion["reviewReasons"] = ["GOALKEEPER_RECENTLY_EXCLUDED"]
    return {"events": [save, stale_exclusion], "timeAnchors": []}


def test_rereplay_drops_stale_goalkeeper_reasons_for_a_single_goalkeeper() -> None:
    replay = replay_goalkeepers(_stale_save_draft(), _lineup([1, 7]), PROFILE)
    save, later_save = replay.draft["events"]

    assert save["resolvedCapNumber"] == 1
    assert save["needsReview"] is False
    assert save["reviewReasons"] == []
    assert later_save["needsReview"] is False
    assert later_save["reviewReasons"] == []


def test_rereplay_keeps_event_level_reasons_while_dropping_stale_goalkeeper_ones() -> None:
    draft = _stale_save_draft("ORIENTATION_POLARITY_REPAIRED", "OPPONENT_GOALKEEPER_SIDE")

    replay = replay_goalkeepers(draft, _lineup([1, 7]), PROFILE)
    save = replay.draft["events"][0]

    assert save["resolvedCapNumber"] == 1
    assert save["needsReview"] is True
    assert save["reviewReasons"] == ["ORIENTATION_POLARITY_REPAIRED", "OPPONENT_GOALKEEPER_SIDE"]
    assert replay.rows[0].reason_code is None


def test_rereplay_drops_a_stale_non_possession_actor_reason() -> None:
    draft = _stale_save_draft(REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS)

    save = replay_goalkeepers(draft, _lineup([1, 7]), PROFILE).draft["events"][0]

    assert save["resolvedCapNumber"] == 1
    assert save["needsReview"] is False
    assert save["reviewReasons"] == []


def test_summary_and_report_lines() -> None:
    replay = _replay()
    summary = replay.to_dict()
    lines = replay.render_lines()

    assert summary["goalkeeperCaps"] == [1, 13]
    assert summary["fieldPlayerAutoConfirmsBefore"] == [3, 6]
    assert summary["resolvedToStartingGoalkeeper"] == [2, 3, 4, 6]
    assert summary["rows"][1]["resolvedCapAfter"] == 1
    assert any("Resolved to the starting goalkeeper: 4/4" in line for line in lines)
    assert summary["labels"][_MAPPED]["rankedFirst"]["numerator"] == 4
    assert any("ranked first (mapped): 66.7% (4/6)" in line for line in lines)
    assert any(
        "e03 Goal conceded 802.0s: auto-confirmed #7 -> review resolved #1 [#1, #13]" in line
        for line in lines
    )


# -------------------------------------------------------------------- CLI


def _write_inputs(tmp_path: Path) -> tuple[Path, Path]:
    draft = v3_like_draft()
    draft_path = tmp_path / "draft.json"
    labels_path = tmp_path / "labels.json"
    draft_path.write_text(json.dumps(draft), encoding="utf-8")
    labels_path.write_text(
        v3_like_truth(draft).model_dump_json(by_alias=True, exclude_none=True), encoding="utf-8"
    )
    return draft_path, labels_path


def _cli(draft: Path, *extra: str) -> int:
    return cli_main(
        ["replay-goalkeepers", "--draft", str(draft), "--snapshot", str(SAMPLE_SNAPSHOT_PATH)]
        + list(extra)
    )


def test_cli_replays_scores_and_writes_both_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft_path, labels_path = _write_inputs(tmp_path)
    draft_out, json_out = tmp_path / "out.json", tmp_path / "summary.json"

    code = _cli(
        draft_path,
        "--labels",
        str(labels_path),
        "--starting-gk-cap",
        "1",
        "--draft-out",
        str(draft_out),
        "--json-out",
        str(json_out),
    )

    assert code == 0
    assert "Goalkeeper rows: 4" in capsys.readouterr().out
    replayed = json.loads(draft_out.read_text(encoding="utf-8"))
    assert replayed["events"][2]["candidateLineupIds"][0]["capNumber"] == 1
    assert json.loads(json_out.read_text(encoding="utf-8"))["startingGoalkeeperCap"] == 1


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--starting-gk-cap", "7"], "does not match a goalkeeper"),
        (["--tolerance-sec", "-1"], "--tolerance-sec"),
        (["--labels", "missing.json"], "input file not found"),
        (["--draft-out", "same.json", "--json-out", "same.json"], "must be different files"),
    ],
)
def test_cli_rejects_invalid_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str], message: str
) -> None:
    draft_path, _ = _write_inputs(tmp_path)
    resolved = [str(tmp_path / item) if item.endswith(".json") else item for item in extra]

    assert _cli(draft_path, *resolved) == 2
    assert message in capsys.readouterr().err


def test_cli_never_overwrites_the_draft(tmp_path: Path) -> None:
    draft_path, _ = _write_inputs(tmp_path)
    before = draft_path.read_text(encoding="utf-8")

    assert _cli(draft_path, "--json-out", str(draft_path)) == 2
    assert draft_path.read_text(encoding="utf-8") == before
