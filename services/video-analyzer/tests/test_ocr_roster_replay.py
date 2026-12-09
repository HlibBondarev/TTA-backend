"""Offline replay of persisted OCR readings with the event-role roster (#210)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.support import load_sample_snapshot
from video_analyzer.cli import main as cli_main
from video_analyzer.eval.ocr_roster_replay import (
    RosterReplay,
    event_definition_for_name,
    replay_ocr_roster,
)
from video_analyzer.sport import WaterPoloProfile
from video_analyzer.sport import water_polo_ids as wp

PROFILE = WaterPoloProfile()


def _raw(consensus: int | None, confidence: float, **scores: float) -> dict[str, Any]:
    """A persisted ``ocr.rawResponse`` naming ``consensus`` plus other candidate caps."""
    candidates = {consensus: confidence} if consensus is not None else {}
    candidates.update({int(cap.removeprefix("c")): score for cap, score in scores.items()})
    return {
        "tile_readings": [],
        "consensus_cap_number": consensus,
        "confidence": confidence,
        "candidate_numbers": [{"cap_number": c, "score": s} for c, s in candidates.items()],
        "observed_cap_color": "white",
        "reasoning": "",
    }


def _record(index: int, name: str, raw: dict[str, Any] | None) -> dict[str, Any]:
    record: dict[str, Any] = {"eventIndex": index, "eventName": name, "videoTimeSec": 10.0 * index}
    if raw is not None:
        record["ocr"] = {"resolvedCapNumber": None, "rawResponse": raw}
    return record


def _replay(records: list[dict[str, Any]], min_cap_confidence: float = 0.8) -> RosterReplay:
    snapshot = load_sample_snapshot()
    return replay_ocr_roster(
        {record["eventIndex"]: record for record in records},
        snapshot.lineup,
        snapshot.event_definitions,
        PROFILE,
        min_cap_confidence=min_cap_confidence,
    )


def test_event_067_sprint_won_no_longer_resolves_to_the_goalkeeper_cap() -> None:
    record = _record(67, "Sprint Won", _raw(13, 0.85, c3=0.15))

    replay = _replay([record])

    row = replay.row_for(67)
    assert row is not None
    assert row.role == "field"
    assert row.before.resolved_cap_number == 13
    assert row.resolves_before is True
    assert row.after.resolved_cap_number is None
    assert row.resolves_after is False
    assert 13 not in row.allowed_after
    assert 1 not in row.allowed_after


def test_candidates_are_reranked_without_the_goalkeeper_cap() -> None:
    replay = _replay([_record(67, "Sprint Won", _raw(13, 0.85, c3=0.15))])

    row = replay.row_for(67)

    assert row is not None
    assert [cap for cap, _ in row.before.ranking] == [13, 3]
    assert [cap for cap, _ in row.after.ranking] == [3]
    assert row.ranking_changed is True
    assert row.resolution_changed is True


def test_field_reading_on_a_field_event_is_unchanged() -> None:
    replay = _replay([_record(5, "Steal", _raw(7, 0.92, c3=0.2))])

    row = replay.row_for(5)

    assert row is not None
    assert row.before == row.after
    assert row.changed is False
    assert row.resolves_before is True
    assert row.resolves_after is True
    assert replay.changed_rows == []


def test_goalkeeper_error_rejects_a_field_cap_and_keeps_the_goalkeeper() -> None:
    field = _record(1, "Goalkeeper Error", _raw(7, 0.9, c13=0.3))
    goalkeeper = _record(2, "Goalkeeper Error", _raw(13, 0.9, c7=0.2))

    replay = _replay([field, goalkeeper])

    rejected, kept = replay.row_for(1), replay.row_for(2)
    assert rejected is not None
    assert kept is not None
    assert rejected.role == "goalkeeper"
    assert rejected.after.resolved_cap_number is None
    assert [cap for cap, _ in rejected.after.ranking] == [13]
    assert kept.after.resolved_cap_number == 13
    assert [cap for cap, _ in kept.after.ranking] == [13]


def test_summary_counts_and_render_list_only_changed_rows() -> None:
    replay = _replay(
        [
            _record(67, "Sprint Won", _raw(13, 0.85, c3=0.15)),
            _record(5, "Steal", _raw(7, 0.92)),
            _record(6, "Save", None),
        ]
    )

    lines = replay.render_lines()

    assert replay.resolves_before == 2
    assert replay.resolves_after == 1
    assert [row.event_index for row in replay.rejected_rows] == [67]
    assert "OCR readings replayed: 2" in lines
    assert "Confident resolutions (>= 0.80): 2 -> 1" in lines
    assert len([line for line in lines if line.startswith("e0")]) == 1
    assert lines[-1].startswith("e067 Sprint Won")


def test_threshold_decides_the_confident_resolution_counts() -> None:
    replay = _replay([_record(5, "Steal", _raw(7, 0.75))], min_cap_confidence=0.7)

    assert replay.resolves_before == 1
    assert _replay([_record(5, "Steal", _raw(7, 0.75))]).resolves_before == 0


def test_confidence_that_rounds_up_to_the_threshold_does_not_resolve() -> None:
    # round(0.79996, 4) == 0.8: the unrounded float is what the live matcher compares.
    replay = _replay([_record(5, "Steal", _raw(7, 0.79996))])

    row = replay.row_for(5)

    assert row is not None
    assert row.resolves_before is False
    assert row.resolves_after is False
    assert row.before.to_dict()["confidence"] == 0.8


def test_confidence_above_a_custom_threshold_resolves_despite_rounding_down() -> None:
    # round(0.75004, 4) == 0.75, which is below the threshold the unrounded value passes.
    replay = _replay([_record(5, "Steal", _raw(7, 0.75004))], min_cap_confidence=0.75001)

    row = replay.row_for(5)

    assert row is not None
    assert row.resolves_before is True
    assert row.resolves_after is True
    assert row.before.to_dict()["confidence"] == 0.75


def test_unusable_records_are_skipped_or_reported() -> None:
    broken = _record(3, "Steal", {"consensus_cap_number": "not a number"})
    no_raw = {"eventIndex": 4, "eventName": "Steal", "ocr": {"resolvedCapNumber": 7}}

    replay = _replay([broken, no_raw, _record(5, "Steal", None)])

    assert replay.rows == []
    assert replay.skipped_event_indices == [3, 4]


def test_unknown_event_name_keeps_the_whole_lineup() -> None:
    replay = _replay([_record(9, "Mystery Event", _raw(13, 0.9))])

    row = replay.row_for(9)

    assert row is not None
    assert row.role == "unknown"
    assert row.allowed_before == row.allowed_after
    assert row.changed is False


def test_goal_name_resolves_to_the_ocr_capable_positive_definition() -> None:
    definitions = load_sample_snapshot().event_definitions

    assert event_definition_for_name("Goal", definitions, PROFILE) == wp.GOAL
    assert event_definition_for_name("Save", definitions, PROFILE) == wp.SAVE
    assert event_definition_for_name("Nope", definitions, PROFILE) is None


def test_to_dict_is_json_serializable_with_before_and_after() -> None:
    replay = _replay([_record(67, "Sprint Won", _raw(13, 0.85, c3=0.15))])

    payload = json.loads(json.dumps(replay.to_dict(), allow_nan=False))

    assert payload["confidentResolutionsBefore"] == 1
    assert payload["confidentResolutionsAfter"] == 0
    assert payload["rows"][0]["before"]["resolvedCapNumber"] == 13
    assert payload["rows"][0]["after"]["resolvedCapNumber"] is None


# --------------------------------------------------------------------------------- CLI


def _write_debug_dir(tmp_path: Path) -> tuple[Path, Path]:
    debug_dir = tmp_path / "debug"
    debug_dir.mkdir()
    records = [
        _record(67, "Sprint Won", _raw(13, 0.85, c3=0.15)),
        _record(5, "Steal", _raw(7, 0.92)),
    ]
    for record in records:
        path = debug_dir / f"event_{record['eventIndex']:03d}_pass2.json"
        path.write_text(json.dumps(record), encoding="utf-8")
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps(load_sample_snapshot().model_dump(mode="json", by_alias=True)), encoding="utf-8"
    )
    return debug_dir, snapshot


def test_cli_prints_the_before_after_summary_and_writes_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    debug_dir, snapshot = _write_debug_dir(tmp_path)
    report = tmp_path / "out" / "report.json"
    before = {path.name: path.read_bytes() for path in debug_dir.iterdir()}

    status = cli_main(
        [
            "replay-ocr-roster",
            "--debug-dir",
            str(debug_dir),
            "--snapshot",
            str(snapshot),
            "--json-out",
            str(report),
        ]
    )

    out = capsys.readouterr().out
    assert status == 0
    assert "e067 Sprint Won" in out
    assert "before #13@0.85 -> after none@0.15" in out
    assert json.loads(report.read_text(encoding="utf-8"))["confidentResolutionsAfter"] == 1
    assert {path.name: path.read_bytes() for path in debug_dir.iterdir()} == before


def test_cli_refuses_to_overwrite_a_pass2_record(tmp_path: Path) -> None:
    debug_dir, snapshot = _write_debug_dir(tmp_path)
    record = debug_dir / "event_005_pass2.json"
    original = record.read_bytes()

    status = cli_main(
        [
            "replay-ocr-roster",
            "--debug-dir",
            str(debug_dir),
            "--snapshot",
            str(snapshot),
            "--json-out",
            str(record),
        ]
    )

    assert status == 2
    assert record.read_bytes() == original


@pytest.mark.parametrize("threshold", ["-0.1", "1.5", "nan"])
def test_cli_rejects_an_invalid_threshold(
    tmp_path: Path, threshold: str, capsys: pytest.CaptureFixture[str]
) -> None:
    debug_dir, snapshot = _write_debug_dir(tmp_path)

    status = cli_main(
        [
            "replay-ocr-roster",
            "--debug-dir",
            str(debug_dir),
            "--snapshot",
            str(snapshot),
            f"--min-cap-confidence={threshold}",
        ]
    )

    assert status == 2
    assert "--min-cap-confidence" in capsys.readouterr().err


def test_cli_reports_a_missing_debug_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, snapshot = _write_debug_dir(tmp_path)

    status = cli_main(
        [
            "replay-ocr-roster",
            "--debug-dir",
            str(tmp_path / "missing"),
            "--snapshot",
            str(snapshot),
        ]
    )

    assert status == 2
    assert "debug directory not found" in capsys.readouterr().err


def test_cli_reports_an_unreadable_pass2_record_as_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    debug_dir, snapshot = _write_debug_dir(tmp_path)
    unreadable = debug_dir / "event_005_pass2.json"
    original = Path.read_text

    def failing_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == unreadable:
            raise PermissionError("access denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", failing_read_text)

    status = cli_main(
        ["replay-ocr-roster", "--debug-dir", str(debug_dir), "--snapshot", str(snapshot)]
    )

    captured = capsys.readouterr()
    assert status == 2
    assert "cannot replay the cap roster" in captured.err
    assert "access denied" in captured.err
    assert captured.out == ""
