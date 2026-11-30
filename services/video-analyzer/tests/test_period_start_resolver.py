"""First-touch ``PeriodStart`` timing (issue #177)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from video_analyzer.cli import main as cli_main
from video_analyzer.eval.period_replay import rules_for_replay
from video_analyzer.pass1.models import (
    UNVERIFIED_REASON,
    Pass1AnchorCandidate,
    Pass1EventCandidate,
)
from video_analyzer.pass1.period_segmenter import (
    PERIOD_BOUNDARY_INFERRED,
    PeriodSegmenter,
    clean_active_seconds,
)
from video_analyzer.pass1.period_start_resolver import (
    PERIOD_START_FIRST_TOUCH,
    PERIOD_START_FIRST_TOUCH_BLOCKED,
    PERIOD_START_FIRST_TOUCH_ESTIMATED,
    FirstTouchRules,
    resolve_first_touch_starts,
)
from video_analyzer.schemas.draft import FoulImpact, TimeAnchorType
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import DefaultProfile, WaterPoloProfile

START = TimeAnchorType.PERIOD_START
END = TimeAnchorType.PERIOD_END
STOP = TimeAnchorType.STOPPAGE_START
RESUME = TimeAnchorType.STOPPAGE_END

RULES = FirstTouchRules.for_profile(WaterPoloProfile())
SPRINT_WHISTLE_EVIDENCE = "Referee whistle for the Period 1 sprint swim-off"

# v3 full match: sprint whistles, Pass 1 sprint events (1174 s is the Sprint Lost candidate the
# verifier dropped as an opponent-won Sprint Won) and the labelled first ball touches.
V3_WHISTLES = (9.0, 560.5, 1163.5, 1799.0)
V3_SPRINTS = ((18.5, wp.SPRINT_WON), (568.0, wp.SPRINT_WON), (1174.0, wp.SPRINT_LOST))
V3_SPRINTS += ((1806.0, wp.SPRINT_WON),)
V3_FIRST_TOUCHES = (16.0, 567.5, 1171.0, 1807.0)
V3_PERIOD_ENDS = (543.0, 1156.5, 1784.5, 2404.5)


def _anchor(
    time_sec: float, anchor_type: TimeAnchorType = START, period: int = 1, evidence: str = ""
) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(
        video_time_sec=time_sec,
        period_number=period,
        type=anchor_type,
        confidence=0.95,
        evidence=evidence or None,
        verified=True,
    )


def _event(
    time_sec: float, event_id: EventDefinitionId = wp.SPRINT_WON, period: int = 1
) -> Pass1EventCandidate:
    names = {wp.SPRINT_WON: "Sprint Won", wp.SPRINT_LOST: "Sprint Lost"}
    name = names.get(event_id, "Steal")
    definition = EventDefinition(
        prompt_code=name.upper().replace(" ", "_"),
        event_definition_id=event_id,
        name=name,
        short_name=name,
        is_positive=event_id == wp.SPRINT_WON,
        is_shot=False,
        score=0,
        foul_impact=FoulImpact.NONE,
        penalty_duration_seconds=None,
    )
    return Pass1EventCandidate(
        video_time_sec=time_sec,
        definition=definition,
        period_number=period,
        is_lead_to_goal=False,
        actor_bbox_normalized=None,
        pool_zone_hint=None,
        cap_color_hint=None,
        confidence=0.9,
    )


def _period(whistle: float = 9.0, end: float = 543.0) -> list[Pass1AnchorCandidate]:
    return [_anchor(whistle, evidence=SPRINT_WHISTLE_EVIDENCE), _anchor(end, END)]


# ----------------------------------------------------------------------------- acceptance


def test_sprint_event_inside_the_window_becomes_the_period_start() -> None:
    anchors = _period()

    result = resolve_first_touch_starts(anchors, [_event(18.5)], RULES)

    start = anchors[0]
    assert start.video_time_sec == 18.5
    assert start.needs_review is False
    assert "sprint whistle at 9.0s" in (start.evidence or "")
    assert (start.evidence or "").startswith(SPRINT_WHISTLE_EVIDENCE)
    assert result.decisions[0].source == "event"
    assert any("sprint whistle at 9.0s" in warning for warning in result.warnings)


def test_missing_sprint_event_estimates_the_first_touch_and_flags_the_start() -> None:
    anchors = _period()

    result = resolve_first_touch_starts(anchors, [], RULES)

    start = anchors[0]
    assert start.video_time_sec == 16.5
    assert start.needs_review is True
    assert PERIOD_START_FIRST_TOUCH_ESTIMATED in (start.evidence or "")
    assert "sprint whistle at 9.0s" in (start.evidence or "")
    assert any(PERIOD_START_FIRST_TOUCH_ESTIMATED in warning for warning in result.warnings)


def test_sprint_event_before_the_whistle_is_ignored() -> None:
    anchors = _period()

    result = resolve_first_touch_starts(anchors, [_event(8.0)], RULES)

    assert anchors[0].video_time_sec == 16.5
    assert result.decisions[0].source == "estimated"


def test_earliest_of_two_sprint_candidates_wins() -> None:
    anchors = _period()
    events = [_event(20.0, wp.SPRINT_LOST), _event(17.0)]

    result = resolve_first_touch_starts(anchors, events, RULES)

    assert anchors[0].video_time_sec == 17.0
    assert result.decisions[0].event_time_sec == 17.0


def test_v3_sprint_events_put_period_starts_within_two_seconds_of_the_first_touch() -> None:
    anchors: list[Pass1AnchorCandidate] = []
    for number, (whistle, end) in enumerate(zip(V3_WHISTLES, V3_PERIOD_ENDS, strict=True), 1):
        anchors += [_anchor(whistle, period=number), _anchor(end, END, period=number)]
    events = [_event(time_sec, event_id) for time_sec, event_id in V3_SPRINTS]

    resolve_first_touch_starts(anchors, events, RULES)

    starts = [a.video_time_sec for a in anchors if a.type == START]
    errors_after = [abs(s - t) for s, t in zip(starts, V3_FIRST_TOUCHES, strict=True)]
    errors_before = [abs(w - t) for w, t in zip(V3_WHISTLES, V3_FIRST_TOUCHES, strict=True)]
    assert starts == [18.5, 568.0, 1174.0, 1806.0]
    assert sum(errors_after) / 4 == pytest.approx(1.75)
    assert sum(errors_after) / 4 <= 2.0
    assert sum(errors_before) / 4 == pytest.approx(7.375)


# ----------------------------------------------------------------------------- edge cases


def test_sprint_event_beyond_the_window_is_ignored() -> None:
    anchors = _period()

    resolve_first_touch_starts(anchors, [_event(24.5)], RULES)

    assert anchors[0].video_time_sec == 16.5


def test_unverified_sprint_event_is_ignored() -> None:
    anchors = _period()
    sprint = _event(18.5)
    sprint.review_reasons.append(UNVERIFIED_REASON)

    resolve_first_touch_starts(anchors, [sprint], RULES)

    assert anchors[0].video_time_sec == 16.5


def test_non_sprint_event_never_marks_the_first_touch() -> None:
    anchors = _period()
    goal = _event(12.0)
    goal.definition = EventDefinition(
        prompt_code="GOAL",
        event_definition_id=wp.GOAL,
        name="Goal",
        short_name="G",
        is_positive=True,
        is_shot=True,
        score=1,
        foul_impact=FoulImpact.NONE,
        penalty_duration_seconds=None,
    )

    resolve_first_touch_starts(anchors, [goal], RULES)

    assert anchors[0].video_time_sec == 16.5


def test_start_never_moves_to_or_past_the_next_anchor_of_its_period() -> None:
    anchors = [*_period(), _anchor(14.0, STOP), _anchor(40.0, RESUME)]

    result = resolve_first_touch_starts(anchors, [_event(18.5)], RULES)

    start = anchors[0]
    assert start.video_time_sec == 9.0
    assert start.needs_review is True
    assert PERIOD_START_FIRST_TOUCH_BLOCKED in (start.evidence or "")
    assert result.decisions[0].source == "blocked"
    assert clean_active_seconds(anchors) > 0.0


def test_anchor_coincident_with_the_whistle_blocks_the_move() -> None:
    anchors = [*_period(), _anchor(9.0, STOP), _anchor(40.0, RESUME)]

    result = resolve_first_touch_starts(anchors, [], RULES)

    assert anchors[0].video_time_sec == 9.0
    assert result.decisions[0].source == "blocked"
    assert clean_active_seconds(anchors) == pytest.approx(503.0)


def test_estimate_is_used_when_the_sprint_event_lies_past_the_next_anchor() -> None:
    anchors = [*_period(), _anchor(17.0, STOP), _anchor(40.0, RESUME)]

    resolve_first_touch_starts(anchors, [_event(18.5)], RULES)

    assert anchors[0].video_time_sec == 16.5


def test_anchor_of_another_period_does_not_block_the_start() -> None:
    anchors = [*_period(), _anchor(12.0, STOP, period=2)]

    resolve_first_touch_starts(anchors, [_event(18.5)], RULES)

    assert anchors[0].video_time_sec == 18.5


def test_inferred_start_moves_onto_a_sprint_event_but_is_never_estimated() -> None:
    inferred = f"{PERIOD_BOUNDARY_INFERRED}: inferred from the first evidence of the period."
    snapped = [_anchor(560.0, evidence=inferred), _anchor(1156.5, END)]
    kept = [_anchor(1160.0, period=2, evidence=inferred), _anchor(1784.5, END, period=2)]

    result = resolve_first_touch_starts([*snapped, *kept], [_event(568.0)], RULES)

    assert snapped[0].video_time_sec == 568.0
    assert "inferred period start at 560.0s" in (snapped[0].evidence or "")
    assert kept[0].video_time_sec == 1160.0
    assert kept[0].evidence == inferred
    assert [d.source for d in result.decisions] == ["event", "unchanged"]


def test_resolving_twice_is_idempotent() -> None:
    anchors = _period()
    resolve_first_touch_starts(anchors, [], RULES)

    again = resolve_first_touch_starts(anchors, [], RULES)

    assert anchors[0].video_time_sec == 16.5
    assert again.decisions == []
    assert (anchors[0].evidence or "").count(PERIOD_START_FIRST_TOUCH) == 1


def test_profile_without_first_touch_events_leaves_starts_unchanged() -> None:
    anchors = _period()

    result = resolve_first_touch_starts(
        anchors, [_event(18.5)], FirstTouchRules.for_profile(DefaultProfile())
    )

    assert anchors[0].video_time_sec == 9.0
    assert result.decisions == []


def test_events_between_whistle_and_first_touch_stay_in_the_period() -> None:
    rules = rules_for_replay(WaterPoloProfile(), periods_count=4, period_minutes=8.0)
    anchors = [_anchor(9.0), _anchor(543.0, END), _anchor(560.5), _anchor(1156.5, END)]
    early = _event(12.0, wp.STEAL)
    sprint = _event(568.0)
    segmented = PeriodSegmenter(rules).segment(anchors, [early, sprint], 2410.0)

    resolve_first_touch_starts(segmented.anchors, segmented.events, RULES)

    starts = [a.video_time_sec for a in segmented.anchors if a.type == START]
    assert starts == [16.5, 568.0]
    assert early.period_number == 1
    assert sprint.period_number == 2
    assert sprint.video_time_sec >= starts[1]


# ----------------------------------------------------------------------------- replay CLI

EVAL_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "eval"
SYNTHETIC_TRUTH = EVAL_FIXTURES / "synthetic_full_match_ground_truth.json"
SYNTHETIC_DRAFT = EVAL_FIXTURES / "synthetic_full_match_draft.json"


def test_replay_anchors_cli_refines_the_draft_and_reports_first_touch_errors(
    tmp_path: Path,
) -> None:
    draft_out = tmp_path / "refined.json"
    summary_out = tmp_path / "summary.json"

    status = cli_main(
        [
            "replay-anchors",
            "--draft",
            str(SYNTHETIC_DRAFT),
            "--labels",
            str(SYNTHETIC_TRUTH),
            "--draft-out",
            str(draft_out),
            "--json-out",
            str(summary_out),
        ]
    )

    assert status == 0
    refined = json.loads(draft_out.read_text(encoding="utf-8"))
    starts = [a["videoTimeSec"] for a in refined["timeAnchors"] if a["type"] == "PeriodStart"]
    assert starts == [21.0, 333.3]
    summary = json.loads(summary_out.read_text(encoding="utf-8"))
    assert [item["source"] for item in summary["periodStarts"]] == ["event", "estimated"]
    assert summary["periodStartMaeBeforeSec"] == pytest.approx(3.1)
    assert summary["periodStartMaeAfterSec"] == pytest.approx(6.65)


def test_replay_anchors_cli_rejects_missing_inputs_and_clashing_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.json"
    same = str(tmp_path / "out.json")

    assert cli_main(["replay-anchors", "--draft", str(missing), "--draft-out", same]) == 2
    assert "input file not found" in capsys.readouterr().err
    args = ["replay-anchors", "--draft", str(SYNTHETIC_DRAFT), "--draft-out", same]
    assert cli_main([*args, "--json-out", same]) == 2
    assert "must be different files" in capsys.readouterr().err


def test_replay_anchors_cli_reports_an_invalid_draft(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([]), encoding="utf-8")

    status = cli_main(
        ["replay-anchors", "--draft", str(bad), "--draft-out", str(tmp_path / "o.json")]
    )

    assert status == 2
    assert "cannot replay the anchor refinement" in capsys.readouterr().err
