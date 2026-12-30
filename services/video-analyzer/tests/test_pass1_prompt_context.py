"""Pass 1 prompt rules, clip context and the absolute ``goal_side`` field (#182)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from google.genai import types

from tests.support import (
    CODE_SAVE,
    CODE_STEAL,
    find_definition,
    make_candidate,
    make_context,
)
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.chunk_context import (
    ChunkPeriodEstimator,
    ChunkPeriodHint,
    Pass1ChunkContext,
    hinted_defended_sides,
)
from video_analyzer.pass1.deduplicator import EventDeduplicator
from video_analyzer.pass1.gemini_client import (
    BasePass1Analyzer,
    GeminiPass1Analyzer,
    _build_pass1_response_schema,
)
from video_analyzer.pass1.models import (
    Pass1ChunkResult,
    Pass1RawAnchor,
    Pass1RawEvent,
)
from video_analyzer.pass1.period_segmenter import PeriodRules
from video_analyzer.pass1.prompt_builder import Pass1PromptBuilder
from video_analyzer.pass2.auto_confirm_gates import goal_side_inconsistent
from video_analyzer.pipeline.orientation import resolve_match_orientation
from video_analyzer.pipeline.parallel import ordered_lagged_map
from video_analyzer.pipeline.polarity_repair import PolarityRepairer
from video_analyzer.schemas.draft import DraftEvent, TimeAnchorType
from video_analyzer.schemas.request import RuntimeHints
from video_analyzer.sport import AnalysisContext, DefaultProfile
from video_analyzer.sport.profile import WaterPoloProfile

RULES = PeriodRules(
    periods_count=4,
    nominal_period_sec=480.0,
    period_start_lead_sec=15.0,
    breaks_sec=(120.0, 180.0, 120.0, 120.0),
)
DURATION_SEC = 3000.0
PROFILE = WaterPoloProfile()


def _chunk(index: int, start: float, end: float) -> VideoChunk:
    return VideoChunk(index=index, start_sec=start, end_sec=end, path=Path(f"c{index}.mp4"))


def _hinted_context(side: str | None = "left") -> AnalysisContext:
    return make_context(
        hints=RuntimeHints(
            tracked_cap_color_hint="white",
            opponent_cap_color_hint="blue",
            period1_defended_side=side,  # type: ignore[arg-type]
        )
    )


def _prompt(
    context: AnalysisContext | None = None,
    chunk: VideoChunk | None = None,
    chunk_context: Pass1ChunkContext | None = None,
) -> str:
    return Pass1PromptBuilder().build_chunk_prompt(
        context or make_context(), chunk or _chunk(5, 1500.0, 1800.0), chunk_context
    )


def _block(prompt: str, title: str) -> str:
    """The markdown section ``### title`` up to the next section."""
    start = prompt.index(f"### {title}\n")
    end = prompt.find("\n\n###", start)
    return prompt[start:end] if end >= 0 else prompt[start:]


# ------------------------------------------------------------------ prompt rule snapshots


def test_exclusion_rules_snapshot() -> None:
    assert _block(_prompt(), "Exclusions") == (
        "### Exclusions\n"
        "- An exclusion is signalled by a LONG referee whistle, the referee's arm pointing toward "
        "the re-entry corner, and the excluded player swimming to the re-entry area next to the "
        "goal line of their own team.\n"
        "- `Exclusion` (NEGATIVE): a TRACKED-team player is excluded. `Exclusion Earned` "
        "(POSITIVE): an OPPONENT player is excluded after a tracked player drew the foul. Decide "
        "by the cap color of the player who swims to the re-entry area.\n"
        "- An exclusion is NEVER a `Save` and NEVER a `Goal` of either polarity, even when it "
        "happens in front of a goal. Report the exclusion, not a goalkeeper action.\n"
        "- The long exclusion whistle does NOT stop the clock: never report a `StoppageStart` / "
        "`StoppageEnd` pair for it; play continues with a numerical advantage."
    )


def test_the_prompt_does_not_call_a_save_a_shot(sample_context: AnalysisContext) -> None:
    lines = _prompt(sample_context).splitlines()

    save, shot = (
        next(line for line in lines if f"short={short_name} " in line)
        for short_name in ("ASV", "SOG")
    )

    assert "isShot=false" in save
    assert "isShot=true" in shot


def test_opponent_miss_rule_snapshot() -> None:
    disambiguation = _block(_prompt(), "Event Disambiguation")

    assert (
        "- Opponent misses: an opponent shot that misses the goal defended by the tracked team "
        "(wide, over the bar, or off the frame without a touch) is NOT a `Save`, NOT a NEGATIVE "
        "`Goal` and NOT a `Steal`. Report it only as the opponent's action with `acting_team` "
        "`opponent`, unless the tracked goalkeeper or a tracked player actually touches the ball."
    ) in disambiguation


def test_orientation_rules_snapshot_without_per_clip_direction_redetection() -> None:
    prompt = _prompt()

    assert "detect the direction again in every clip" not in prompt
    assert _block(prompt, "Pool Orientation And Goal Side") == (
        "### Pool Orientation And Goal Side\n"
        "- When the Clip Context states the resolved match orientation, it is authoritative: the "
        "tracked team defends that goal and attacks the opposite one for the whole period. Never "
        "contradict it.\n"
        "- Otherwise, at the start of the chunk, locate the two goals and decide whether the "
        "TRACKED TEAM attacks the LEFT or the RIGHT goal (use the cap colors and the "
        "goalkeepers). Report it as `tracked_attack_direction` (`left`, `right` or `unknown`).\n"
        "- Set `goal_side` on every event to the goal NEAREST the action as seen in the frame: "
        "`left` or `right`, or null when the action is not near either goal. `goal_side` is "
        "absolute: never derive it from team-relative wording such as `tracked_goal_area` or "
        "`opponent_goal_area`.\n"
        "- Set `acting_team` on every event to `tracked`, `opponent` or `unknown`, based on the "
        "cap color of the acting player."
    )


def test_goal_side_critical_rule_snapshot() -> None:
    assert (
        "7. Set `goal_side` for every event to the absolute goal nearest the action (`left` or "
        "`right` as seen in the frame), or null when it is not near a goal.\n"
    ) in _prompt()


def test_anchor_cues_state_the_first_touch_and_restart_contracts() -> None:
    prompt = _prompt()

    assert (
        "`PeriodStart` (the period clock starts at the first ball touch after the sprint "
        "swim-off whistle; report this anchor at the sprint swim-off WHISTLE, the pipeline moves "
        "it to the first touch)"
    ) in prompt
    assert (
        "`StoppageEnd` (the actual restart whistle when the ball is put back into live play, "
        "NOT the first whistle after a goal nor an earlier call-back, substitution or premature "
        "whistle)"
    ) in prompt


def test_default_profile_keeps_generic_cues_and_no_sport_rules() -> None:
    prompt = _prompt(make_context(profile=DefaultProfile()))

    assert "`PeriodStart` (period start whistle)" in prompt
    assert "### Exclusions" not in prompt
    assert "### Clip Context" in prompt


# ------------------------------------------------------------------ clip context snapshots


def test_clip_context_without_any_prior_knowledge() -> None:
    assert _block(_prompt(), "Clip Context") == (
        "### Clip Context\n"
        "- Absolute position: this clip covers 1500.0s to 1800.0s of the full match video. Use it "
        "only to place the clip in the match; `time_sec` stays relative to the clip start.\n"
        "- Period: unknown in advance; decide `period_number` from the clip itself.\n"
        "- Match orientation: not resolved in advance; report `tracked_attack_direction` from "
        "what this clip shows."
    )


def test_clip_context_with_exact_period_and_hinted_orientation_after_the_swap() -> None:
    chunk_context = Pass1ChunkContext(ChunkPeriodHint(3, known_until_sec=1600.0))

    block = _block(_prompt(_hinted_context(), chunk_context=chunk_context), "Clip Context")

    assert block == (
        "### Clip Context\n"
        "- Absolute position: this clip covers 1500.0s to 1800.0s of the full match video. Use it "
        "only to place the clip in the match; `time_sec` stays relative to the clip start.\n"
        "- Period: this clip starts in period 3 (from the time anchors of earlier clips); a new "
        "period may still start inside the clip.\n"
        "- Resolved match orientation (authoritative): the tracked team defends the LEFT goal in "
        "period(s) 1, 2 and the RIGHT goal in period(s) 3, 4.\n"
        "- In period 3 the tracked team defends the RIGHT goal and attacks the LEFT goal."
    )


def test_clip_context_with_a_gap_says_this_period_or_a_later_one() -> None:
    chunk_context = Pass1ChunkContext(ChunkPeriodHint(2, known_until_sec=1499.9))

    block = _block(_prompt(_hinted_context(), chunk_context=chunk_context), "Clip Context")

    assert (
        "- Period: earlier clips, analysed up to 1499.9s, were in period 2; this clip starts in "
        "period 2 or a later one."
    ) in block
    # The period is not certain, so no per-period side is claimed.
    assert "- In period" not in block
    assert "defends the LEFT goal in period(s) 1, 2" in block


@pytest.mark.parametrize(("known_until", "exact"), [(1500.0, True), (1499.999, False)])
def test_period_hint_is_exact_only_when_earlier_chunks_reach_the_chunk_start(
    known_until: float, exact: bool
) -> None:
    assert ChunkPeriodHint(1, known_until).is_exact_for(_chunk(1, 1500.0, 1800.0)) is exact


def test_prompt_digest_changes_with_the_chunk_context(sample_context: AnalysisContext) -> None:
    analyzer = GeminiPass1Analyzer(api_key="k", model_name="m")
    chunk = _chunk(1, 300.0, 600.0)

    plain = analyzer.describe_request(sample_context, chunk)
    with_period = analyzer.describe_request(
        sample_context, chunk, Pass1ChunkContext(ChunkPeriodHint(1, 600.0))
    )

    assert plain.prompt_sha256 != with_period.prompt_sha256
    assert analyzer.describe_request(sample_context, chunk, None) == plain


def test_base_analyzer_ignores_the_chunk_context(sample_context: AnalysisContext) -> None:
    class _Fixed(BasePass1Analyzer):
        def analyze_chunk(self, context, chunk):
            return Pass1ChunkResult()

    result = _Fixed().analyze_chunk_in_context(
        sample_context, _chunk(0, 0.0, 300.0), Pass1ChunkContext(ChunkPeriodHint(1, 0.0))
    )

    assert result == Pass1ChunkResult()


# ------------------------------------------------------------------ hinted orientation


def test_hinted_sides_follow_the_half_time_swap() -> None:
    assert hinted_defended_sides(_hinted_context("right")) == {
        1: "right",
        2: "right",
        3: "left",
        4: "left",
    }


def test_no_hint_means_no_stated_orientation() -> None:
    assert hinted_defended_sides(_hinted_context(None)) is None


def test_default_profile_never_swaps_ends() -> None:
    context = make_context(
        hints=RuntimeHints(period1_defended_side="left"), profile=DefaultProfile()
    )

    assert set((hinted_defended_sides(context) or {}).values()) == {"left"}


# ---------------------------------------------------------- expected period from earlier chunks


def _start(time_sec: float, period: int = 1) -> Pass1RawAnchor:
    return Pass1RawAnchor(
        time_sec=time_sec, period_number=period, type=TimeAnchorType.PERIOD_START, confidence=0.9
    )


def _end(time_sec: float, period: int = 1) -> Pass1RawAnchor:
    return Pass1RawAnchor(
        time_sec=time_sec, period_number=period, type=TimeAnchorType.PERIOD_END, confidence=0.9
    )


def _result(*anchors: Pass1RawAnchor) -> Pass1ChunkResult:
    return Pass1ChunkResult(time_anchors=list(anchors))


def test_no_earlier_chunk_gives_no_period() -> None:
    estimator = ChunkPeriodEstimator(RULES, DURATION_SEC)

    assert estimator.estimate(_chunk(0, 0.0, 300.0), []) is None


def test_no_observed_period_start_gives_no_period() -> None:
    estimator = ChunkPeriodEstimator(RULES, DURATION_SEC)
    earlier = [(_chunk(0, 0.0, 300.0), _result())]

    assert estimator.estimate(_chunk(1, 290.0, 590.0), earlier) is None


def test_period_comes_from_the_latest_observed_start_of_earlier_chunks() -> None:
    estimator = ChunkPeriodEstimator(RULES, DURATION_SEC)
    earlier = [
        (_chunk(0, 0.0, 600.0), _result(_start(10.0), _end(590.0))),
        # The model labelled period 2 as period 1; segmentation renumbers it by time.
        (_chunk(1, 590.0, 1200.0), _result(_start(160.0, period=1))),
    ]

    hint = estimator.estimate(_chunk(2, 1190.0, 1790.0), earlier)

    assert hint == ChunkPeriodHint(period_number=2, known_until_sec=1200.0)
    assert hint is not None
    assert hint.is_exact_for(_chunk(2, 1190.0, 1790.0))


def test_global_timeline_offsets_of_earlier_chunks_are_normalized() -> None:
    estimator = ChunkPeriodEstimator(RULES, DURATION_SEC)
    earlier = [
        (_chunk(0, 0.0, 600.0), _result(_start(10.0), _end(590.0))),
        (_chunk(1, 590.0, 1200.0), _result(_start(750.0))),  # global time, > chunk length
    ]

    hint = estimator.estimate(_chunk(2, 1190.0, 1790.0), earlier)

    assert hint is not None
    assert hint.period_number == 2


def test_a_start_after_the_chunk_start_is_not_used() -> None:
    estimator = ChunkPeriodEstimator(RULES, DURATION_SEC)
    earlier = [
        (_chunk(0, 0.0, 600.0), _result(_start(10.0), _end(590.0))),
        (_chunk(1, 590.0, 1200.0), _result(_start(160.0))),
    ]

    hint = estimator.estimate(_chunk(1, 700.0, 1300.0), earlier)

    assert hint is not None
    assert hint.period_number == 1


def test_context_for_wraps_the_estimate() -> None:
    estimator = ChunkPeriodEstimator(RULES, DURATION_SEC)
    earlier = [(_chunk(0, 0.0, 600.0), _result(_start(10.0)))]

    context = estimator.context_for(_chunk(1, 590.0, 1190.0), earlier)

    assert context == Pass1ChunkContext(ChunkPeriodHint(1, 600.0))


# ------------------------------------------------------------------ lagged map


@pytest.mark.parametrize("workers", [1, 3])
@pytest.mark.parametrize("lag", [1, 2, 3])
def test_lagged_map_shows_each_task_the_results_up_to_its_lag(workers: int, lag: int) -> None:
    def task(item: int, prior: list[int]) -> int:
        time.sleep(0.001 * ((7 - item) % 3))
        assert prior == list(range(max(0, item - lag + 1)))
        return item

    assert ordered_lagged_map(task, range(7), workers, lag=lag) == list(range(7))


def test_lagged_map_prior_results_do_not_depend_on_the_worker_count() -> None:
    seen: dict[int, dict[int, list[int]]] = {}

    def record(workers: int):
        lock = threading.Lock()

        def task(item: int, prior: list[int]) -> int:
            with lock:
                seen.setdefault(workers, {})[item] = list(prior)
            return item * 10

        return task

    for workers in (1, 2, 4):
        ordered_lagged_map(record(workers), range(6), workers, lag=2)

    assert seen[1] == seen[2] == seen[4]


def test_lagged_map_raises_the_earliest_failure_and_never_hangs() -> None:
    def task(item: int, prior: list[int]) -> int:
        if item == 1:
            raise ValueError("boom 1")
        return item

    with pytest.raises(ValueError, match="boom 1"):
        ordered_lagged_map(task, range(8), 3, lag=1)


def test_lagged_map_handles_empty_and_single_inputs() -> None:
    assert ordered_lagged_map(lambda item, prior: item, [], 3, lag=3) == []
    assert ordered_lagged_map(lambda item, prior: (item, prior), [5], 3, lag=3) == [(5, [])]


# ------------------------------------------------------------------ goal_side schema and parser


def test_pass1_schema_restricts_goal_side_to_left_right_or_null() -> None:
    schema = _build_pass1_response_schema(types)

    items = schema.properties["period_events"].items
    goal_side = items.properties["goal_side"]
    assert goal_side.enum == ["left", "right"]
    assert goal_side.nullable is True
    assert "goal_side" not in items.required


@pytest.mark.parametrize("value", ["left", "right", None])
def test_parser_accepts_goal_side(value: str | None) -> None:
    payload = {
        "period_events": [
            {
                "time_sec": 1.0,
                "prompt_code": CODE_STEAL,
                "period_number": 1,
                "confidence": 0.9,
                "goal_side": value,
            }
        ],
        "time_anchors": [],
    }

    result = GeminiPass1Analyzer._validate_payload_dict(payload, chunk_index=0)

    assert result.period_events[0].goal_side == value


@pytest.mark.parametrize("value", ["unknown", "LEFT", "tracked_goal", "center", ""])
def test_parser_rejects_unknown_goal_side_values(value: str) -> None:
    payload = {
        "period_events": [
            {
                "time_sec": 1.0,
                "prompt_code": CODE_STEAL,
                "period_number": 1,
                "confidence": 0.9,
                "goal_side": value,
            }
        ],
        "time_anchors": [],
    }

    with pytest.raises(RuntimeError, match="failed schema validation for chunk 4"):
        GeminiPass1Analyzer._validate_payload_dict(payload, chunk_index=4)


def test_goal_side_never_leaks_into_the_draft_event_contract() -> None:
    assert "goal_side" not in DraftEvent.model_fields


# ------------------------------------------------------------------ goal_side downstream


def _raw(code: str, time_sec: float, goal_side: str | None, zone: str | None = None):
    return Pass1RawEvent(
        time_sec=time_sec,
        prompt_code=code,
        period_number=1,
        confidence=0.9,
        goal_side=goal_side,  # type: ignore[arg-type]
        pool_zone_hint=zone,
    )


def _dedup(*chunk_events: tuple[VideoChunk, list[Pass1RawEvent]]):
    context = make_context()
    results = [(chunk, Pass1ChunkResult(period_events=events)) for chunk, events in chunk_events]
    return EventDeduplicator().process_detailed(
        results, context.event_catalog, 600.0, 0.5, context.profile
    )


def test_deduplicator_keeps_goal_side_and_fills_it_on_merge() -> None:
    first, second = _chunk(0, 0.0, 120.0), _chunk(1, 100.0, 220.0)

    result = _dedup(
        (first, [_raw(CODE_SAVE, 110.0, None)]), (second, [_raw(CODE_SAVE, 10.5, "left")])
    )

    assert len(result.candidates) == 1
    assert result.candidates[0].goal_side == "left"


def test_deduplicator_never_merges_events_at_different_goals() -> None:
    first, second = _chunk(0, 0.0, 120.0), _chunk(1, 100.0, 220.0)

    result = _dedup(
        (first, [_raw(CODE_SAVE, 110.0, "right")]), (second, [_raw(CODE_SAVE, 10.5, "left")])
    )

    assert [c.goal_side for c in result.candidates] == ["right", "left"]


def test_observed_goal_side_prefers_goal_side_over_the_zone_hint() -> None:
    context = make_context()
    reported = make_candidate(context, "Save", pool_zone_hint="right_goal")
    reported.goal_side = "left"
    zone_only = make_candidate(context, "Save", pool_zone_hint="right_goal")
    relative = make_candidate(context, "Save", pool_zone_hint="tracked_goal_area")

    assert reported.observed_goal_side() == "left"
    assert zone_only.observed_goal_side() == "right"
    assert relative.observed_goal_side() is None


def test_polarity_repair_uses_goal_side_with_a_relative_zone_hint() -> None:
    context = make_context()
    save = make_candidate(context, "Save", pool_zone_hint="tracked_goal_area")
    save.goal_side = "right"  # the tracked team attacks the right goal in period 1
    orientation = resolve_match_orientation(ends_swap_after_period=2, hint="left")

    result = PolarityRepairer(PROFILE, context.event_catalog, "white").repair([save], orientation)

    assert result.events == [save]
    assert save.definition == find_definition(context, "Shot on Goal")
    assert "ORIENTATION_POLARITY_REPAIRED" in save.review_reasons


def test_side_gate_uses_goal_side() -> None:
    context = make_context()
    shot = make_candidate(context, "Shot on Goal", pool_zone_hint="center")
    shot.orientation_defended_side = "left"
    shot.goal_side = "left"

    assert goal_side_inconsistent(shot, PROFILE) is True
    shot.goal_side = "right"
    assert goal_side_inconsistent(shot, PROFILE) is False


def test_goalkeeper_side_gate_uses_goal_side() -> None:
    context = make_context()
    save = make_candidate(context, "Save", pool_zone_hint="center", attack_direction="right")
    save.goal_side = "right"

    assert PROFILE.goalkeeper_side_violation(
        save.definition.event_definition_id,
        save.effective_attack_direction(),
        save.observed_goal_side(),
    )


# ------------------------------------------------------------------ review follow-ups (PR #198)


def test_deduplicator_never_merges_a_zone_side_with_a_conflicting_goal_side() -> None:
    first, second = _chunk(0, 0.0, 120.0), _chunk(1, 100.0, 220.0)

    result = _dedup(
        (first, [_raw(CODE_SAVE, 110.0, None, zone="left_goal")]),
        (second, [_raw(CODE_SAVE, 10.5, "right")]),
    )

    assert [c.observed_goal_side() for c in result.candidates] == ["left", "right"]


@pytest.mark.parametrize(
    ("first_side", "first_zone", "second_side", "second_zone"),
    [
        (None, "left_goal", "left", None),  # same side, different representations
        (None, "tracked_goal_area", "right", None),  # relative zone observes no side
        (None, None, None, None),  # no observation at all
    ],
)
def test_deduplicator_merges_matching_or_missing_goal_sides(
    first_side: str | None,
    first_zone: str | None,
    second_side: str | None,
    second_zone: str | None,
) -> None:
    first, second = _chunk(0, 0.0, 120.0), _chunk(1, 100.0, 220.0)

    result = _dedup(
        (first, [_raw(CODE_SAVE, 110.0, first_side, zone=first_zone)]),
        (second, [_raw(CODE_SAVE, 10.5, second_side, zone=second_zone)]),
    )

    assert len(result.candidates) == 1


def test_lagged_map_submit_failure_releases_waiting_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    import video_analyzer.pipeline.parallel as parallel

    class _FailingExecutor(ThreadPoolExecutor):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.submits = 0

        def submit(self, *args, **kwargs):
            self.submits += 1
            if self.submits == 3:
                raise RuntimeError("cannot start thread")
            return super().submit(*args, **kwargs)

    monkeypatch.setattr(parallel, "ThreadPoolExecutor", _FailingExecutor)
    started: list[int] = []
    outcome: list[BaseException] = []

    def run() -> None:
        try:
            ordered_lagged_map(lambda item, prior: started.append(item), range(5), 3, lag=1)
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion below
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=10.0)

    assert not worker.is_alive()
    assert [str(exc) for exc in outcome] == ["cannot start thread"]
    assert started == []


def test_lagged_map_does_not_start_a_task_cancelled_while_waiting() -> None:
    cancelled = threading.Event()
    started: list[int] = []

    class _Cancelled(RuntimeError):
        pass

    def before_task() -> None:
        if cancelled.is_set():
            raise _Cancelled("job cancelled")

    def task(item: int, prior: list[int]) -> int:
        started.append(item)
        if item == 0:
            time.sleep(0.05)  # task 1 is already waiting for this result
            cancelled.set()
        return item

    with pytest.raises(_Cancelled):
        ordered_lagged_map(task, range(2), 2, lag=1, before_task=before_task)

    assert started == [0]
