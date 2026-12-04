"""Orphaned stoppage starts contradicted by live play at their dropped end (#202)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

# The CLI is imported first: it loads the debug and verifier packages in a cycle-free order.
from video_analyzer.cli import main as cli_main
from video_analyzer.debug import load_replay_bundle
from video_analyzer.debug.models import VerdictsArtifact, verdicts_path
from video_analyzer.eval.anchor_replay import (
    artifact_end_judgements,
    drop_live_play_contradicted_stoppages,
    replay_anchor_refinement,
)
from video_analyzer.eval.period_replay import anchor_payload, draft_anchor_candidates
from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.pass1.stoppage_plausibility import (
    STOPPAGE_END_INFERRED,
    STOPPAGE_START_CONTRADICTED_BY_LIVE_PLAY,
    StoppageEndJudgement,
    StoppageRules,
    close_orphaned_stoppage_starts,
)
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport.profile import DefaultProfile, WaterPoloProfile

STOP = TimeAnchorType.STOPPAGE_START
RESUME = TimeAnchorType.STOPPAGE_END
END = TimeAnchorType.PERIOD_END

PROFILE = WaterPoloProfile()
RULES = StoppageRules.for_profile(PROFILE)

ROOT = Path(__file__).resolve().parents[1]
V4_DRAFT = ROOT / "output" / "full_match_v4_draft.json"
V4_DEBUG_DIR = ROOT / "debug" / "full_match_v4"
# The three fake stoppages of v4 closed by an inferred end (free throw, exclusion, missed shot).
V4_CONTRADICTED = [(101.0, 116.0), (1012.0, 1027.0), (2168.0, 2183.0)]


def _anchor(time_sec: float, anchor_type: TimeAnchorType, period: int = 1) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(
        video_time_sec=time_sec,
        period_number=period,
        type=anchor_type,
        confidence=0.95,
        evidence="Pass 1 evidence.",
        verified=True,
    )


def _live(time_sec: float, confidence: float = 0.92) -> StoppageEndJudgement:
    return StoppageEndJudgement(video_time_sec=time_sec, is_live_play=True, confidence=confidence)


def _times(anchors: list[Pass1AnchorCandidate]) -> list[tuple[str, float]]:
    ordered = sorted(anchors, key=lambda a: a.video_time_sec)
    return [(a.type.value, a.video_time_sec) for a in ordered]


# ----------------------------------------------------------------------------- the rule


def test_trailing_start_contradicted_by_live_play_is_dropped_without_an_inferred_end() -> None:
    start = _anchor(101.0, STOP)
    anchors = [_anchor(50.0, STOP), _anchor(70.0, RESUME), start, _anchor(543.0, END)]

    kept, warnings = close_orphaned_stoppage_starts(
        anchors, RULES, [_anchor(112.0, RESUME)], [_live(112.0)]
    )

    assert _times(kept) == [("StoppageStart", 50.0), ("StoppageEnd", 70.0), ("PeriodEnd", 543.0)]
    assert len(warnings) == 1
    assert warnings[0].startswith(STOPPAGE_START_CONTRADICTED_BY_LIVE_PLAY)
    assert "101.0s" in warnings[0]
    assert "112.0s" in warnings[0]


def test_superseded_start_contradicted_by_live_play_is_dropped_and_the_next_start_kept() -> None:
    anchors = [_anchor(1012.0, STOP), _anchor(1065.0, STOP), _anchor(1085.0, RESUME)]

    kept, warnings = close_orphaned_stoppage_starts(anchors, RULES, (), [_live(1020.0, 0.9)])

    assert _times(kept) == [("StoppageStart", 1065.0), ("StoppageEnd", 1085.0)]
    assert [w.split(":")[0] for w in warnings] == [STOPPAGE_START_CONTRADICTED_BY_LIVE_PLAY]


def test_threshold_is_an_inclusive_lower_bound() -> None:
    anchors = [_anchor(100.0, STOP)]
    threshold = RULES.live_play_contradiction_confidence

    at_threshold, _ = close_orphaned_stoppage_starts(
        anchors, RULES, [_anchor(104.0, RESUME)], [_live(104.0, threshold)]
    )

    assert at_threshold == []


@pytest.mark.parametrize(
    "judgement",
    [
        pytest.param(_live(108.0, confidence=0.6), id="low-confidence"),
        pytest.param(_live(116.0), id="later-than-the-inferred-duration"),
        pytest.param(StoppageEndJudgement(108.0, False, 0.95), id="not-live-play"),
        pytest.param(StoppageEndJudgement(108.0, None, None), id="unknown-judgement"),
    ],
)
def test_weak_or_late_live_play_still_infers_the_end(judgement: StoppageEndJudgement) -> None:
    anchors = [_anchor(100.0, STOP)]

    kept, warnings = close_orphaned_stoppage_starts(
        anchors, RULES, [_anchor(judgement.video_time_sec, RESUME)], [judgement]
    )

    assert _times(kept) == [("StoppageStart", 100.0), ("StoppageEnd", 115.0)]
    assert warnings[0].startswith(STOPPAGE_END_INFERRED)


def test_without_judgements_the_orphan_closer_is_unchanged() -> None:
    anchors = [_anchor(100.0, STOP)]

    kept, warnings = close_orphaned_stoppage_starts(anchors, RULES, [_anchor(104.0, RESUME)])

    assert _times(kept) == [("StoppageStart", 100.0), ("StoppageEnd", 115.0)]
    assert warnings[0].startswith(STOPPAGE_END_INFERRED)


def test_live_play_after_the_next_anchor_belongs_to_the_next_stoppage() -> None:
    # The end at 112 s follows the next start at 110 s, so it is not the 100 s start's end.
    anchors = [_anchor(100.0, STOP), _anchor(110.0, STOP), _anchor(140.0, RESUME)]

    kept, warnings = close_orphaned_stoppage_starts(anchors, RULES, (), [_live(112.0)])

    assert ("StoppageStart", 100.0) in _times(kept)
    assert warnings[0].startswith(STOPPAGE_END_INFERRED)


def test_the_earliest_dropped_end_after_the_start_decides() -> None:
    anchors = [_anchor(100.0, STOP)]
    judgements = [_live(110.0), StoppageEndJudgement(104.0, False, 0.95)]

    kept, _ = close_orphaned_stoppage_starts(anchors, RULES, [_anchor(104.0, RESUME)], judgements)

    assert ("StoppageStart", 100.0) in _times(kept)


def test_zero_threshold_disables_the_rule() -> None:
    rules = replace(RULES, live_play_contradiction_confidence=0.0)
    anchors = [_anchor(100.0, STOP)]

    kept, _ = close_orphaned_stoppage_starts(
        anchors, rules, [_anchor(104.0, RESUME)], [_live(104.0)]
    )

    assert _times(kept) == [("StoppageStart", 100.0), ("StoppageEnd", 115.0)]


def test_profiles_define_the_threshold() -> None:
    assert PROFILE.live_play_contradiction_confidence == pytest.approx(0.8)
    assert DefaultProfile().live_play_contradiction_confidence == 0.0


# ----------------------------------------------------------------------------- offline replay


def _draft_anchors_after_inference() -> list[Pass1AnchorCandidate]:
    """Anchors as an older run wrote them: both orphaned starts closed with an inferred end."""
    anchors = [_anchor(18.0, TimeAnchorType.PERIOD_START), _anchor(101.0, STOP)]
    anchors += [_anchor(230.0, STOP), _anchor(543.0, END)]
    closed, _ = close_orphaned_stoppage_starts(
        anchors, RULES, [_anchor(112.0, RESUME), _anchor(240.0, RESUME)]
    )
    # Round-trip through the draft payload, exactly as the replay reads a draft.
    return draft_anchor_candidates({"timeAnchors": [anchor_payload(a) for a in closed]})


def test_replay_removes_a_contradicted_start_with_its_inferred_end() -> None:
    anchors = _draft_anchors_after_inference()
    judgements = [_live(112.0), StoppageEndJudgement(240.0, False, 0.95)]

    kept, pairs, warnings = drop_live_play_contradicted_stoppages(anchors, RULES, judgements)

    assert pairs == [(101.0, 116.0)]
    assert _times(kept) == [
        ("PeriodStart", 18.0),
        ("StoppageStart", 230.0),
        ("StoppageEnd", 245.0),
        ("PeriodEnd", 543.0),
    ]
    assert [w.split(":")[0] for w in warnings] == [STOPPAGE_START_CONTRADICTED_BY_LIVE_PLAY]


def test_replay_without_judgements_keeps_every_anchor() -> None:
    anchors = _draft_anchors_after_inference()

    kept, pairs, warnings = drop_live_play_contradicted_stoppages(anchors, RULES, ())

    assert kept == anchors
    assert pairs == []
    assert warnings == []


def test_replay_never_removes_a_real_stoppage_pair() -> None:
    anchors = [_anchor(101.0, STOP), _anchor(130.0, RESUME)]

    kept, pairs, _ = drop_live_play_contradicted_stoppages(anchors, RULES, [_live(112.0)])

    assert kept == anchors
    assert pairs == []


def _record(time_sec: float, label: str, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "item_id": int(time_sec),
        "item_kind": "anchor",
        "video_time_sec": time_sec,
        "period_number": 1,
        "label": label,
        "clip_start_sec": time_sec - 3.0,
        "clip_end_sec": time_sec + 15.0,
        "fps": 4,
        "status": "verdict",
        "verdict": "drop",
        "is_live_play": True,
        "confidence": 0.92,
        "survived": False,
    }
    record.update(overrides)
    return record


def test_artifact_judgements_keep_only_stoppage_ends_the_verifier_dropped() -> None:
    artifact = VerdictsArtifact(
        job_id=uuid4(),
        verifier_enabled=True,
        verdicts=[
            _record(112.0, "StoppageEnd"),
            _record(130.0, "StoppageEnd", verdict="keep", survived=True),
            _record(101.0, "StoppageStart"),
            _record(150.0, "StoppageEnd", status="missing", verdict=None, confidence=None),
            _record(160.0, "StoppageEnd", item_kind="event"),
        ],
    )

    assert artifact_end_judgements(artifact) == [StoppageEndJudgement(112.0, True, 0.92)]


@pytest.mark.skipif(
    not (V4_DRAFT.is_file() and V4_DEBUG_DIR.is_dir()),
    reason="local v4 draft and debug artifacts are not committed",
)
def test_anchor_replay_on_the_local_v4_draft_removes_the_three_fake_stoppages() -> None:
    draft = json.loads(V4_DRAFT.read_text(encoding="utf-8"))
    verdicts = load_replay_bundle(V4_DEBUG_DIR).verdicts
    assert verdicts is not None

    baseline = replay_anchor_refinement(draft, PROFILE)
    replay = replay_anchor_refinement(
        draft, PROFILE, end_judgements=artifact_end_judgements(verdicts)
    )

    assert replay.contradicted_stoppages == V4_CONTRADICTED
    removed = {time for pair in V4_CONTRADICTED for time in pair}
    before = [(a["type"], a["videoTimeSec"]) for a in baseline.draft["timeAnchors"]]
    after = [(a["type"], a["videoTimeSec"]) for a in replay.draft["timeAnchors"]]
    assert after == [item for item in before if item[1] not in removed]
    assert replay.draft["events"] == draft["events"]


# ----------------------------------------------------------------------------- CLI


def _write(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _cli_inputs(tmp_path: Path, *, with_verdicts: bool = True) -> tuple[Path, Path]:
    anchors = _draft_anchors_after_inference()
    draft = _write(
        tmp_path / "draft.json",
        {"timeAnchors": [anchor_payload(a) for a in anchors], "events": []},
    )
    debug_dir = tmp_path / "debug"
    verdicts = [_record(112.0, "StoppageEnd")] if with_verdicts else []
    artifact = VerdictsArtifact(job_id=uuid4(), verifier_enabled=True, verdicts=verdicts)
    _write(verdicts_path(debug_dir), artifact.model_dump(mode="json", by_alias=True))
    return draft, debug_dir


def test_cli_replay_anchors_applies_the_debug_dir_verdicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, debug_dir = _cli_inputs(tmp_path)
    draft_out, json_out = tmp_path / "out" / "draft.json", tmp_path / "out" / "summary.json"

    status = cli_main(
        [
            "replay-anchors",
            "--draft",
            str(draft),
            "--debug-dir",
            str(debug_dir),
            "--draft-out",
            str(draft_out),
            "--json-out",
            str(json_out),
        ]
    )

    assert status == 0
    assert "Live-play contradicted stoppages: [(101.0, 116.0)]" in capsys.readouterr().out
    times = [a["videoTimeSec"] for a in json.loads(draft_out.read_text("utf-8"))["timeAnchors"]]
    assert 101.0 not in times
    assert 116.0 not in times
    summary = json.loads(json_out.read_text(encoding="utf-8"))
    assert summary["contradictedStoppages"] == [[101.0, 116.0]]


def test_cli_replay_anchors_never_overwrites_the_consumed_verdicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, debug_dir = _cli_inputs(tmp_path)
    verdicts = verdicts_path(debug_dir)
    before = verdicts.read_text(encoding="utf-8")

    status = cli_main(
        [
            "replay-anchors",
            "--draft",
            str(draft),
            "--debug-dir",
            str(debug_dir),
            "--draft-out",
            str(verdicts),
        ]
    )

    assert status == 2
    assert verdicts.read_text(encoding="utf-8") == before


def test_cli_replay_anchors_without_debug_dir_keeps_the_inferred_stoppages(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, _ = _cli_inputs(tmp_path)
    draft_out = tmp_path / "out" / "draft.json"

    status = cli_main(["replay-anchors", "--draft", str(draft), "--draft-out", str(draft_out)])

    assert status == 0
    assert "Live-play contradicted stoppages: none" in capsys.readouterr().out
    times = [a["videoTimeSec"] for a in json.loads(draft_out.read_text("utf-8"))["timeAnchors"]]
    assert {101.0, 116.0} <= set(times)
