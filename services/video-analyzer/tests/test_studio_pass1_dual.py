"""Neutral Pass 1 of Match Studio and its projection onto both teams (#279)."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import types as genai_types

from tests.protocol_support import CLEAN_ROWS, GUEST_TEAM, HOME_TEAM, studio_snapshot
from tests.studio_analysis_support import (
    ACTOR_BOX,
    OTHER_BOX,
    PERIOD_END,
    PERIOD_START,
    STOPPAGE_END,
    STOPPAGE_START,
    FakeAnalysisFFmpeg,
    FakeVision,
    catalog_by_id,
    heard,
    match_periods,
    protocol_of,
    seen,
    studio_context,
)
from tests.studio_support import create_request, video_probe
from tests.support import load_sample_snapshot, make_context, with_penalty_duration
from video_analyzer.media.ffmpeg_client import FFmpegCancelledError, VideoChunk
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass1.period_segmenter import PERIOD_BOUNDARY_INFERRED
from video_analyzer.sport import AnalysisContext
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import StoppageReason
from video_analyzer.studio.draft_models import StudioCapColors
from video_analyzer.studio.dual_prompt import build_dual_prompt
from video_analyzer.studio.dual_vision import (
    AnchorObservation,
    GeminiDualPass1Analyzer,
    PhysicalChunkResult,
    build_dual_response_schema,
)
from video_analyzer.studio.errors import StudioVisionModelError
from video_analyzer.studio.match_clock import MatchPeriods
from video_analyzer.studio.pass1_dual import (
    DualPass1,
    DualPass1Job,
    PhysicalTimeline,
    analysed_sides,
    project_action,
    resolve_cap_colors,
)
from video_analyzer.studio.physical_actions import (
    ACTION_RULES,
    PhysicalAction,
    PhysicalEvent,
    build_action_catalog,
)

HOME_WHITE = StudioCapColors(home_cap_color="white", guest_cap_color="blue", source="hint")
GOAL_REASON = StoppageReason.GOAL
API_KEY = "secret-gemini-key"


def watch(
    vision: FakeVision,
    periods: MatchPeriods,
    tmp_path: Path,
    *,
    max_concurrency: int = 2,
    **job: Any,
) -> PhysicalTimeline:
    duration = periods.spans[-1].end_sec
    values: dict[str, Any] = {
        "video_path": tmp_path / "match_review_1080p.mp4",
        "probe": video_probe(duration_sec=duration, width=1920, height=1080, fps=30.0),
        "snapshot": studio_snapshot(),
        "context": studio_context(),
        "periods": periods,
        "work_dir": tmp_path,
        "cancel_event": threading.Event(),
    }
    return DualPass1(FakeAnalysisFFmpeg(), vision, max_concurrency=max_concurrency).run(
        DualPass1Job(**(values | job))
    )


# --------------------------------------------------------------------- prompt and schema


def _prompt(
    chunk: VideoChunk, periods: MatchPeriods, context: AnalysisContext | None = None
) -> str:
    context = context or studio_context()
    actions = build_action_catalog(context.event_catalog)
    return build_dual_prompt(studio_snapshot(), context.profile, actions, periods, chunk)


def test_prompt_is_neutral_and_names_every_action() -> None:
    prompt = _prompt(VideoChunk(0, 0.0, 120.0, Path("c.mp4")), match_periods((1, 600.0)))

    assert "tracked" not in prompt.lower()
    assert HOME_TEAM not in prompt
    assert GUEST_TEAM not in prompt
    assert "white_attack_direction" in prompt
    assert "valid range 0.0 to 120)" in prompt
    for action in PhysicalAction:
        assert f"- `{action.value}`: " in prompt


@pytest.mark.parametrize(
    ("seconds", "acting"),
    [
        (18, "the excluded player (18s); second player"),
        (22, "the excluded player (22s); second player"),
        (None, "the excluded player; second player"),
    ],
)
def test_prompt_takes_the_duration_of_an_exclusion_from_the_snapshot(
    seconds: int | None, acting: str
) -> None:
    context = make_context(with_penalty_duration(load_sample_snapshot(), seconds))

    prompt = _prompt(VideoChunk(0, 0.0, 120.0, Path("c.mp4")), match_periods((1, 600.0)), context)

    lines = [line for line in prompt.splitlines() if line.startswith("- `EXCLUSION`: ")]
    assert len(lines) == 1
    assert f"temporarily to the re-entry area; acting: {acting}: " in lines[0]
    assert "20 seconds" not in prompt


def test_prompt_tells_where_a_period_begins_and_a_recording_was_interrupted() -> None:
    periods = match_periods((2, 100.0), (2, 100.0), (3, 300.0))

    prompt = _prompt(VideoChunk(1, 90.0, 210.0, Path("c.mp4")), periods)

    assert "- The clip starts in period 2" in prompt
    assert "- At 110.0s the recording of period 3 begins" in prompt
    assert "- At 10.0s the recording was interrupted" in prompt


def test_catalog_leaves_out_actions_without_an_event_definition() -> None:
    catalog = [d for d in studio_context().event_catalog if d.event_definition_id != wp.TIMEOUT]

    actions = build_action_catalog(catalog)

    assert {action.prompt_code for action in actions} == {
        action.value for action in PhysicalAction if action != PhysicalAction.TIMEOUT
    }


def test_response_schema_lists_the_allowed_values() -> None:
    schema = build_dual_response_schema(genai_types)

    event = schema.properties["physical_events"].items
    assert event.properties["action"].enum == [action.value for action in PhysicalAction]
    assert event.properties["acting_cap_color"].enum == ["white", "blue", "unknown"]
    assert schema.properties["time_anchors"].items.required == [
        "time_sec",
        "type",
        "confidence",
        "stoppage_reason",
    ]


# --------------------------------------------------------------------- Gemini client


class _FakeFiles:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def upload(self, file: str) -> SimpleNamespace:
        return SimpleNamespace(name="files/1", state=SimpleNamespace(name="ACTIVE"), uri=None)

    def delete(self, name: str) -> None:
        self.deleted.append(name)


def _gemini(generate: Any) -> GeminiDualPass1Analyzer:
    client = SimpleNamespace(
        files=_FakeFiles(), models=SimpleNamespace(generate_content=lambda **_: generate())
    )
    return GeminiDualPass1Analyzer(api_key=API_KEY, client=client)


def test_gemini_analyzer_parses_the_neutral_answer(tmp_path: Path) -> None:
    text = (
        '{"white_attack_direction": "left", "time_anchors": [], "physical_events": '
        '[{"time_sec": 3, "action": "GOAL", "acting_cap_color": "blue", "confidence": 0.9}]}'
    )
    analyzer = _gemini(lambda: SimpleNamespace(parsed=None, text=text))

    answer = analyzer.analyze(VideoChunk(0, 0.0, 10.0, tmp_path / "c.mp4", 4.0), "prompt")

    assert answer.white_attack_direction == "left"
    assert answer.physical_events[0].acting_cap_color == "blue"


@pytest.mark.parametrize("error_type", [ValueError, RuntimeError, OSError])
def test_gemini_analyzer_never_shows_the_api_key(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[Exception],
) -> None:
    monkeypatch.setattr("video_analyzer.pass1.gemini_client.time.sleep", lambda _: None)

    def fail() -> None:
        raise error_type(f"request to https://host/v1?key={API_KEY} failed")

    analyzer = _gemini(fail)
    chunk = VideoChunk(0, 0.0, 10.0, tmp_path / "c.mp4")

    with caplog.at_level(logging.DEBUG), pytest.raises(StudioVisionModelError) as caught:
        analyzer.analyze(chunk, "prompt")

    logging.getLogger("test").error("analysis failed", exc_info=caught.value)
    assert "[REDACTED]" in str(caught.value)
    assert API_KEY not in str(caught.value)
    assert API_KEY not in caplog.text


def test_gemini_analyzer_tells_that_the_key_is_missing() -> None:
    assert "GEMINI_API_KEY" in (GeminiDualPass1Analyzer(api_key=" ").unavailable_reason or "")
    assert GeminiDualPass1Analyzer(api_key=API_KEY).unavailable_reason is None


# --------------------------------------------------------------------- timeline


def test_one_action_seen_in_two_chunks_is_one_event(tmp_path: Path) -> None:
    # The second chunk starts at 105 s, so both chunks show the block at 110 s.
    block = seen(110.0, "SHOT_BLOCKED", secondary_actor_bbox_normalized=OTHER_BOX)
    vision = FakeVision([block, seen(200.0, "STEAL", "blue")])

    timeline = watch(vision, match_periods((1, 300.0)), tmp_path)

    assert [event.action for event in timeline.events] == ["SHOT_BLOCKED", "STEAL"]
    assert timeline.events[0].video_time_sec == 110.0
    assert timeline.events[0].secondary_bbox == OTHER_BOX
    assert timeline.events[1].acting_color == "blue"
    assert timeline.observation_count == 3
    assert timeline.chunk_count == len(vision.prompts)
    assert len(timeline.usages) == timeline.chunk_count


@pytest.mark.parametrize("whistle", [heard(99.8, PERIOD_END), heard(100.2, PERIOD_START)])
def test_actions_before_and_after_a_break_are_two_events(
    tmp_path: Path, whistle: AnchorObservation
) -> None:
    vision = FakeVision([seen(99.5, "STEAL"), seen(100.5, "STEAL")], [whistle])

    timeline = watch(vision, match_periods((1, 100.0), (2, 300.0)), tmp_path)

    steals = [(event.video_time_sec, event.candidate.period_number) for event in timeline.events]
    assert steals == [(99.5, 1), (100.5, 2)]


def test_a_report_between_two_actions_does_not_join_them(tmp_path: Path) -> None:
    # Nobody saw a break between the first two reports or the last two, but one between the
    # first and the last. The second one is the most certain, so the others could join it.
    vision = FakeVision(
        [
            seen(99.5, "STEAL", confidence=0.8),
            seen(100.1, "STEAL", confidence=0.95),
            seen(100.5, "STEAL", confidence=0.85),
        ],
        [heard(100.3, PERIOD_START)],
    )

    timeline = watch(vision, match_periods((1, 100.0), (2, 300.0)), tmp_path)

    steals = [(event.video_time_sec, event.candidate.period_number) for event in timeline.events]
    assert steals == [(99.5, 1), (100.1, 2)]


class _LateSecondView(FakeVision):
    """Reports every action a little later in the second chunk than in the first one."""

    def analyze(self, chunk: VideoChunk, prompt: str) -> PhysicalChunkResult:
        answer = super().analyze(chunk, prompt)
        for event in answer.physical_events:
            event.time_sec += 0.4 * chunk.index
        return answer


def test_one_action_reported_on_both_sides_of_a_border_is_one_event(tmp_path: Path) -> None:
    # Nobody saw a break between the reports of the two chunks, at 109.8 s and at 110.2 s.
    vision = _LateSecondView([seen(109.8, "STEAL")])

    timeline = watch(vision, match_periods((1, 110.0), (2, 300.0)), tmp_path)

    (steal,) = timeline.events
    assert (steal.video_time_sec, steal.candidate.period_number) == (109.8, 1)
    assert timeline.observation_count == 2


def test_the_recordings_tell_the_periods(tmp_path: Path) -> None:
    vision = FakeVision(
        [seen(50.0, "STEAL"), seen(350.0, "STEAL")],
        [
            heard(20.0, PERIOD_START),
            heard(290.0, PERIOD_END),
            heard(315.0, PERIOD_START),
            heard(560.0, PERIOD_END),
        ],
    )

    timeline = watch(vision, match_periods((2, 300.0), (3, 300.0)), tmp_path)

    assert [event.candidate.period_number for event in timeline.events] == [2, 3]
    boundaries = [(a.period_number, a.type) for a in timeline.anchors]
    assert boundaries == [(2, PERIOD_START), (2, PERIOD_END), (3, PERIOD_START), (3, PERIOD_END)]


def test_missing_boundaries_become_the_edges_of_the_recording(tmp_path: Path) -> None:
    timeline = watch(FakeVision(), match_periods((1, 200.0), (2, 100.0)), tmp_path)

    assert [(a.period_number, a.video_time_sec) for a in timeline.anchors] == [
        (1, 0.0),
        (1, 200.0),
        (2, 200.0),
        (2, 300.0),
    ]
    assert all(a.needs_review for a in timeline.anchors)
    assert all((a.evidence or "").startswith(PERIOD_BOUNDARY_INFERRED) for a in timeline.anchors)


def test_a_restart_in_the_second_half_is_not_a_period_start(tmp_path: Path) -> None:
    vision = FakeVision(anchors=[heard(400.0, PERIOD_START), heard(580.0, PERIOD_END)])

    timeline = watch(vision, match_periods((1, 600.0)), tmp_path)

    assert [a.video_time_sec for a in timeline.anchors] == [0.0, 580.0]
    assert any("Ignored a PeriodStart at 400.0s" in warning for warning in timeline.warnings)


def test_stoppages_outside_the_period_are_dropped(tmp_path: Path) -> None:
    vision = FakeVision(
        anchors=[
            heard(5.0, STOPPAGE_START, GOAL_REASON),
            heard(20.0, PERIOD_START),
            heard(100.0, STOPPAGE_START, GOAL_REASON),
            heard(130.0, STOPPAGE_END),
            heard(560.0, PERIOD_END),
        ]
    )

    timeline = watch(vision, match_periods((1, 600.0)), tmp_path)

    kinds = [a.type for a in timeline.anchors]
    assert kinds == [PERIOD_START, STOPPAGE_START, STOPPAGE_END, PERIOD_END]


def test_a_stoppage_without_a_restart_does_not_end_the_period(tmp_path: Path) -> None:
    vision = FakeVision(anchors=[heard(100.0, STOPPAGE_START, StoppageReason.TIMEOUT)])

    timeline = watch(vision, match_periods((1, 600.0)), tmp_path)

    assert [a.type for a in timeline.anchors] == [PERIOD_START, PERIOD_END]
    assert any("no restart was found" in warning for warning in timeline.warnings)


def test_the_sprint_sets_the_period_start(tmp_path: Path) -> None:
    vision = FakeVision([seen(28.0, "SPRINT_WON", "blue")], [heard(20.0, PERIOD_START)])

    timeline = watch(vision, match_periods((1, 600.0)), tmp_path)

    assert timeline.anchors[0].video_time_sec == 28.0


def test_an_unknown_team_follows_from_the_goal(tmp_path: Path) -> None:
    vision = FakeVision(
        [
            seen(50.0, "SHOT_MISSED", "unknown", goal_side="right"),
            seen(80.0, "PENALTY_FOUL", "unknown", goal_side="right"),
            seen(110.0, "STEAL", "unknown", goal_side="right"),
        ]
    )

    timeline = watch(vision, match_periods((1, 120.0)), tmp_path, white_defended_side="left")

    assert [event.acting_color for event in timeline.events] == ["white", "blue", None]
    doubts = [event.team_doubt for event in timeline.events]
    assert doubts == ["ACTING_TEAM_DERIVED_FROM_GOAL_SIDE"] * 2 + [None]


def test_a_team_that_scores_in_its_own_goal_is_in_doubt(tmp_path: Path) -> None:
    vision = FakeVision(
        [
            seen(50.0, "GOAL", "white", goal_side="right"),
            seen(80.0, "GOAL", "blue", goal_side="right"),
            seen(110.0, "PENALTY_FOUL", "blue", goal_side="left"),
        ]
    )
    periods = match_periods((1, 120.0))

    known = watch(vision, periods, tmp_path / "known", white_defended_side="left").events
    unknown = watch(vision, periods, tmp_path / "unknown").events

    assert [event.acting_color for event in known] == ["white", "blue", "blue"]
    assert [event.color_at_goal for event in known] == ["white", "white", "white"]
    doubts = [event.team_doubt for event in known]
    assert doubts == [None, "ACTING_TEAM_UNCERTAIN", "ACTING_TEAM_UNCERTAIN"]
    # Nobody knows who attacks which goal, so the goal says nothing about the team.
    assert [event.color_at_goal for event in unknown] == [None] * 3
    assert [event.team_doubt for event in unknown] == [None] * 3


def test_the_teams_change_ends_after_the_second_period(tmp_path: Path) -> None:
    vision = FakeVision(
        [
            seen(50.0, "SHOT_MISSED", "unknown", goal_side="right"),
            seen(150.0, "SHOT_MISSED", "unknown", goal_side="right"),
        ]
    )

    timeline = watch(
        vision, match_periods((2, 100.0), (3, 100.0)), tmp_path, white_defended_side="left"
    )

    assert [event.acting_color for event in timeline.events] == ["white", "blue"]


def test_the_timeline_knows_the_goals_of_the_white_team(tmp_path: Path) -> None:
    periods = match_periods((1, 100.0))

    known = watch(FakeVision(), periods, tmp_path / "known", white_defended_side="right")
    unknown = watch(FakeVision(), periods, tmp_path / "unknown")

    assert known.orientation.period1_defended_side == "right"
    assert not unknown.orientation.is_resolved


def test_a_goal_of_both_teams_at_once_is_one_goal_in_doubt(tmp_path: Path) -> None:
    vision = FakeVision(
        [
            seen(50.0, "GOAL", "white", confidence=0.95),
            seen(50.5, "GOAL", "blue", confidence=0.7),
            seen(80.0, "EXCLUSION", "white"),
            seen(80.5, "EXCLUSION", "blue"),
        ]
    )

    timeline = watch(vision, match_periods((1, 120.0)), tmp_path)

    assert [(event.action, event.acting_color) for event in timeline.events] == [
        ("GOAL", "white"),
        ("EXCLUSION", "white"),
        ("EXCLUSION", "blue"),
    ]
    assert timeline.events[0].team_doubt == "ACTING_TEAM_UNCERTAIN"


def test_a_cancelled_analysis_asks_nothing(tmp_path: Path) -> None:
    vision, cancelled = FakeVision(), threading.Event()
    cancelled.set()

    with pytest.raises(FFmpegCancelledError):
        watch(vision, match_periods((1, 100.0)), tmp_path, cancel_event=cancelled)

    assert vision.prompts == {}


def test_progress_grows_with_every_chunk(tmp_path: Path) -> None:
    reported: list[tuple[str, int]] = []

    watch(
        FakeVision(),
        match_periods((1, 330.0)),
        tmp_path,
        progress_callback=lambda stage, percent: reported.append((stage, percent)),
    )

    assert reported == [("pass1_vlm", 23), ("pass1_vlm", 36), ("pass1_vlm", 50)]


# --------------------------------------------------------------------- projection


def _event(action: PhysicalAction, color: Any = "white", second: Any = OTHER_BOX) -> PhysicalEvent:
    definition = catalog_by_id()[ACTION_RULES[action].acting]
    candidate = Pass1EventCandidate(50.0, definition, 1, ACTOR_BOX, None, color, 0.9)
    return PhysicalEvent(action, color, candidate, second)


@pytest.mark.parametrize(
    ("action", "acting", "mirrored"),
    [
        (PhysicalAction.GOAL, wp.GOAL, wp.GOAL_CONCEDED),
        (PhysicalAction.SHOT_SAVED, wp.SHOT_ON_GOAL, wp.SAVE),
        (PhysicalAction.SHOT_BLOCKED, wp.SHOT_BLOCKED, wp.FIELD_BLOCK),
        (PhysicalAction.SPRINT_WON, wp.SPRINT_WON, wp.SPRINT_LOST),
        (PhysicalAction.PENALTY_FOUL, wp.PENALTY_COMMITTED, wp.PENALTY_EARNED),
        (PhysicalAction.PENALTY_SAVED, wp.PENALTY_MISSED, wp.SAVE),
        (PhysicalAction.EXCLUSION, wp.EXCLUSION, wp.EXCLUSION_EARNED),
    ],
)
@pytest.mark.parametrize(
    ("color", "sides"), [("white", ["home", "guest"]), ("blue", ["guest", "home"])]
)
def test_an_action_of_two_teams_gives_both_an_event(
    action: PhysicalAction, acting: Any, mirrored: Any, color: str, sides: list[str]
) -> None:
    views = project_action(_event(action, color), HOME_WHITE, catalog_by_id())

    assert [view.side for view in views] == sides
    assert [view.definition.event_definition_id for view in views] == [acting, mirrored]
    assert [view.is_acting for view in views] == [True, False]
    assert [view.bbox for view in views] == [ACTOR_BOX, OTHER_BOX]


@pytest.mark.parametrize(
    "action", [PhysicalAction.SHOT_POST, PhysicalAction.PENALTY_MISSED, PhysicalAction.STEAL]
)
def test_an_action_of_one_team_has_no_mirror(action: PhysicalAction) -> None:
    views = project_action(_event(action), HOME_WHITE, catalog_by_id())

    assert [view.side for view in views] == ["home"]


def test_a_technical_exclusion_was_earned_by_nobody() -> None:
    views = project_action(
        _event(PhysicalAction.EXCLUSION, second=None), HOME_WHITE, catalog_by_id()
    )

    assert [view.definition.event_definition_id for view in views] == [wp.EXCLUSION]


def test_a_single_team_project_keeps_its_own_events_only() -> None:
    goal, saved = _event(PhysicalAction.GOAL), _event(PhysicalAction.SHOT_SAVED, "blue")

    views = [
        view
        for event in (goal, saved)
        for view in project_action(event, HOME_WHITE, catalog_by_id(), sides=("home",))
    ]

    assert [view.definition.event_definition_id for view in views] == [wp.GOAL, wp.SAVE]


def test_an_action_of_an_unknown_team_gives_no_event() -> None:
    assert project_action(_event(PhysicalAction.GOAL, None), HOME_WHITE, catalog_by_id()) == []


def test_an_event_missing_in_the_catalog_is_left_out() -> None:
    catalog = catalog_by_id()
    del catalog[wp.SAVE]

    views = project_action(_event(PhysicalAction.SHOT_SAVED), HOME_WHITE, catalog)

    assert [view.side for view in views] == ["home"]


# --------------------------------------------------------------------- cap colors


def _project(tmp_path: Path, **values: Any) -> Any:
    from video_analyzer.studio.project_store import StudioProjectStore

    return StudioProjectStore(tmp_path / "projects").create(create_request(**values))


def test_cap_colors_come_from_the_protocol_first(tmp_path: Path) -> None:
    protocol = protocol_of(CLEAN_ROWS)
    swapped = protocol.cap_color_mapping.model_copy(
        update={"home_cap_color": "blue", "guest_cap_color": "white"}
    )
    project = _project(
        tmp_path, protocol=protocol.model_copy(update={"cap_color_mapping": swapped})
    )

    colors = resolve_cap_colors(project, "white")

    assert (colors.home_cap_color, colors.guest_cap_color) == ("blue", "white")
    assert colors.source == "protocol"
    assert colors.side_of("blue") == "home"
    assert colors.color_of("guest") == "white"


@pytest.mark.parametrize(
    ("hint", "home", "source"),
    [("blue", "blue", "hint"), ("white", "white", "hint"), (None, "white", "default_home_white")],
)
def test_cap_colors_without_a_protocol(tmp_path: Path, hint: Any, home: str, source: str) -> None:
    colors = resolve_cap_colors(_project(tmp_path), hint)

    assert (colors.home_cap_color, colors.source) == (home, source)
    assert colors.guest_cap_color != colors.home_cap_color


def test_analysed_sides(tmp_path: Path) -> None:
    assert analysed_sides(_project(tmp_path)) == ("home", "guest")
    single = _project(tmp_path, mode="single_team", single_team_side="guest")
    assert analysed_sides(single) == ("guest",)
