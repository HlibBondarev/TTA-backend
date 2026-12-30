"""Tests of the dual-team analysis from the review video to the draft (#279)."""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import cv2
import numpy as np
import pytest

from tests.protocol_support import CLEAN_ROWS, lineup_id, studio_payload
from tests.studio_analysis_support import (
    GEMINI_KEY,
    OTHER_BOX,
    FakeAnalysisFFmpeg,
    FakeCapResolver,
    FakeDetector,
    FakeVision,
    app_settings,
    film,
    open_play_vision,
    period_map,
    presence,
    protocol_of,
    recordings_of,
    seen,
    studio_project,
    vision_of,
)
from tests.studio_support import source_file, video_probe
from video_analyzer.config import Settings
from video_analyzer.detectors.base import BaseObjectDetector
from video_analyzer.pipeline.factory import build_cap_resolvers
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.studio.analyzer import StudioAnalysisJob, StudioAnalysisResult, StudioAnalyzer
from video_analyzer.studio.draft_models import (
    StudioAnalysisDraft,
    StudioAnalyzeRequest,
    StudioDraftEvent,
)
from video_analyzer.studio.errors import StudioReviewNotReadyError
from video_analyzer.studio.loupe import StudioLoupe
from video_analyzer.studio.pass1_dual import DualPass1
from video_analyzer.studio.pass2_dual import CapResolvers, DualPass2
from video_analyzer.studio.project_models import StudioSegmentMap
from video_analyzer.studio.protocol_refiner import ProtocolRefiner

REVIEW_NAME = "match_review_1080p.mp4"


class Stage:
    """A project, everything the analysis talks to, and the analysis itself."""

    def __init__(
        self,
        tmp_path: Path,
        vision: FakeVision,
        segment_map: StudioSegmentMap,
        resolver: FakeCapResolver | None = None,
        ffmpeg: FakeAnalysisFFmpeg | None = None,
        **project_values: Any,
    ) -> None:
        self.vision = vision
        self.resolver = resolver or FakeCapResolver(white=7, blue=5)
        self.ffmpeg = ffmpeg or FakeAnalysisFFmpeg()
        self.ffmpeg.probes[REVIEW_NAME] = video_probe(
            duration_sec=segment_map.total_duration_sec, width=1920, height=1080, fps=30.0
        )
        self.detectors: list[FakeDetector] = []
        self.settings = app_settings()
        self.project = studio_project(**project_values).with_stitch(
            status="completed", segment_map=segment_map, review_video_filename=REVIEW_NAME
        )
        self.latest_project = self.project
        self.work_dir = tmp_path / "work"
        self.work_dir.mkdir()
        self.cancel_event = threading.Event()
        self.progress: list[tuple[str, int]] = []
        self.on_progress: Callable[[str, int], None] = lambda *_: None
        self.load_detector: Callable[[Settings], BaseObjectDetector] = self._load_detector
        self.refiner: ProtocolRefiner | None = None
        self.create_resolvers: Callable[[Settings], CapResolvers] = lambda _: (self.resolver, None)

    def _load_detector(self, _: Settings) -> FakeDetector:
        self.detectors.append(FakeDetector())
        return self.detectors[-1]

    def _report(self, stage: str, percent: int) -> None:
        self.progress.append((stage, percent))
        self.on_progress(stage, percent)

    def analyze(self, **options: Any) -> StudioAnalysisResult:
        ffmpeg: Any = self.ffmpeg
        analyzer = StudioAnalyzer(
            self.settings,
            ffmpeg,
            DualPass1(ffmpeg, self.vision),
            DualPass2(self.settings, ffmpeg, self.load_detector, self.create_resolvers),
            self.refiner,
        )
        job = StudioAnalysisJob(
            project=self.project,
            request=StudioAnalyzeRequest(**options),
            review_video=self.work_dir.parent / REVIEW_NAME,
            work_dir=self.work_dir,
            cancel_event=self.cancel_event,
            on_progress=self._report,
        )
        self.crop_sheets = job.crop_sheets
        return analyzer.attribute(job, analyzer.analyze(job), self.latest_project)


def protocol_match(tmp_path: Path, *extra: Any, **values: Any) -> Stage:
    """Return a match with a full protocol and a perfect recording."""
    filmed = film(CLEAN_ROWS, lead_sec=6.0)
    return Stage(
        tmp_path,
        vision_of(filmed, *extra),
        period_map(*recordings_of(filmed)),
        **({"protocol": protocol_of(CLEAN_ROWS)} | values),
    )


def open_play(tmp_path: Path, *events: Any, sources: Path | None = None, **values: Any) -> Stage:
    """Return one period without a protocol; it has one stoppage from 200 to 240 seconds."""
    segment_map = period_map((1, 600.0), folder=sources or tmp_path / "missing")
    return Stage(tmp_path, open_play_vision(*events), segment_map, **values)


def events_of(
    result: StudioAnalysisResult, definition_id: UUID, side: str | None = None
) -> list[StudioDraftEvent]:
    return [
        event
        for event in result.draft.events
        if event.event_definition_id == definition_id and side in (None, event.team_side)
    ]


# --------------------------------------------------------------------- with a protocol


def test_a_match_with_a_protocol_becomes_a_complete_draft(tmp_path: Path) -> None:
    stage = protocol_match(tmp_path)

    result = stage.analyze()

    draft = result.draft
    assert (draft.project_id, draft.match_id) == (stage.project.project_id, stage.project.match_id)
    assert draft.cap_colors.source == "protocol"
    assert len(events_of(result, wp.GOAL, "home")) == 6
    assert len(events_of(result, wp.GOAL_CONCEDED, "home")) == 4
    assert len(events_of(result, wp.GOAL, "guest")) == 4
    counts = draft.diagnostics
    assert counts.protocol_matched_count == 21
    assert counts.protocol_dropped_false_goals == 0
    assert counts.pass1_chunks_processed > 0
    assert counts.pass1_raw_observation_count >= counts.physical_event_count == 21
    assert counts.gemini_usage.pass1.usage.call_count == counts.pass1_chunks_processed
    assert counts.timings_sec["total"] >= 0
    goal = events_of(result, wp.GOAL, "home")[0]
    assert goal.match_lineup_id == lineup_id(1, 2)
    assert goal.is_normalized_time_locked
    assert goal.normalized_match_time_sec == 50
    assert not goal.needs_review


def test_false_goals_are_dropped_and_counted(tmp_path: Path) -> None:
    # The protocol has no goal at this time, however sure the vision model is (#236).
    stage = protocol_match(tmp_path, seen(300.0, "GOAL", "blue", confidence=0.99))

    result = stage.analyze()

    assert len(events_of(result, wp.GOAL, "guest")) == 4
    assert result.draft.diagnostics.protocol_dropped_false_goals == 1


def test_the_draft_and_the_evidence_survive_a_round_trip(tmp_path: Path) -> None:
    result = protocol_match(tmp_path).analyze()

    stored = StudioAnalysisDraft.model_validate_json(result.draft.model_dump_json(by_alias=True))

    assert stored == result.draft
    assert result.evidence.draft_id == result.draft.draft_id
    assert [item.event_id for item in result.evidence.events] == [
        event.id for event in result.draft.events
    ]


def test_players_of_the_protocol_are_not_tracked(tmp_path: Path) -> None:
    rows = [(1, "7:10", "white", 2, "Г"), (1, "5:00", "blue", 7, "В")]
    filmed = film(rows)
    stage = Stage(
        tmp_path,
        vision_of(filmed),
        period_map((1, filmed[0].end_sec)),
        protocol=protocol_of(rows),
    )

    result = stage.analyze()

    assert stage.ffmpeg.windows == []
    assert stage.resolver.calls == []
    assert stage.detectors == [] or len(stage.detectors) == 1
    assert list(stage.crop_sheets.iterdir()) == []
    assert result.draft.diagnostics.pass2_windows_processed == 0


# --------------------------------------------------------------------- the players


def test_a_clear_cap_names_the_player_and_leaves_its_evidence(tmp_path: Path) -> None:
    stage = open_play(tmp_path, seen(100.0, "STEAL"), seen(130.0, "STEAL", "blue"))
    stage.vision.events[1].actor_bbox_normalized = OTHER_BOX

    result = stage.analyze()

    ours, theirs = events_of(result, wp.STEAL)
    assert (ours.match_lineup_id, theirs.match_lineup_id) == (lineup_id(1, 7), lineup_id(2, 5))
    assert not ours.needs_review
    evidence = result.evidence.events[0]
    assert evidence.raw_response["consensus_cap_number"] == 7
    assert evidence.observed_cap_color == "white"
    assert evidence.actor.team_class == "tracked"
    for event in (ours, theirs):
        assert event.has_crop_sheet
        assert not event.has_retry_crop_sheet
        sheet = (stage.crop_sheets / f"{event.id}.jpg").read_bytes()
        assert cv2.imdecode(np.frombuffer(sheet, np.uint8), cv2.IMREAD_COLOR) is not None
    assert {call["color"] for call in stage.resolver.calls} == {"white", "blue"}
    assert result.draft.diagnostics.resolved_actor_count == 2
    assert result.draft.diagnostics.pass2_windows_processed == 2
    assert result.draft.diagnostics.gemini_usage.pass2.usage.call_count == 2


def test_both_sides_of_one_action_are_tracked(tmp_path: Path) -> None:
    stage = open_play(
        tmp_path, seen(100.0, "SHOT_BLOCKED", secondary_actor_bbox_normalized=OTHER_BOX)
    )

    result = stage.analyze()

    (shot,), (block,) = events_of(result, wp.SHOT_BLOCKED), events_of(result, wp.FIELD_BLOCK)
    assert shot.mirrored_event_id == block.id
    assert shot.candidate_lineup_ids[0].match_lineup_id == lineup_id(1, 7)
    assert block.candidate_lineup_ids[0].match_lineup_id == lineup_id(2, 5)


def test_nobody_is_tracked_without_a_box_or_a_ball(tmp_path: Path) -> None:
    stage = open_play(
        tmp_path,
        seen(100.0, "STEAL", actor_bbox_normalized=None),
        seen(130.0, "TURNOVER", actor_bbox_normalized=None),
        seen(160.0, "SHOT_SAVED"),
        seen(180.0, "TIMEOUT"),
    )

    result = stage.analyze()

    # The ball leads to the player who lost it. Goalkeepers and timeouts need no tracking.
    assert len(stage.ffmpeg.windows) == 2
    (steal,) = events_of(result, wp.STEAL)
    assert steal.needs_review
    assert not steal.has_crop_sheet


def test_pass_2_can_be_skipped(tmp_path: Path) -> None:
    stage = open_play(tmp_path, seen(100.0, "STEAL"))

    result = stage.analyze(skip_pass2=True)

    assert stage.detectors == []
    assert stage.ffmpeg.windows == []
    (steal,) = events_of(result, wp.STEAL)
    assert steal.needs_review
    assert steal.match_lineup_id is None
    assert result.draft.model_metadata.cap_resolver == "skipped"
    assert result.draft.model_metadata.detector_provider == stage.settings.detector_provider


def test_players_entered_during_the_analysis_count(tmp_path: Path) -> None:
    stage = open_play(tmp_path, seen(100.0, "STEAL"))
    bench = [presence(lineup_id(1, number), 0.0, 600.0) for number in (1, 2, 3, 4, 5, 6)]
    stage.latest_project = stage.project.model_copy(update={"presences": bench})

    result = stage.analyze()

    (steal,) = events_of(result, wp.STEAL)
    assert steal.match_lineup_id is None


def test_changed_match_data_do_not_mix_with_the_analysis(tmp_path: Path) -> None:
    stage = open_play(tmp_path, seen(100.0, "STEAL"))
    stage.latest_project = studio_project(studio_snapshot=studio_payload(homeLineup=[]))

    result = stage.analyze()

    (steal,) = events_of(result, wp.STEAL)
    assert steal.match_lineup_id == lineup_id(1, 7)


def test_a_failing_cap_resolver_does_not_stop_the_analysis(tmp_path: Path) -> None:
    resolver = FakeCapResolver(error=RuntimeError(f"rejected key {GEMINI_KEY}"))
    stage = open_play(tmp_path, seen(100.0, "STEAL"), resolver=resolver)

    result = stage.analyze()

    (steal,) = events_of(result, wp.STEAL)
    assert steal.needs_review
    assert steal.has_crop_sheet
    warnings = " ".join(result.draft.diagnostics.warnings)
    assert "rejected key" in warnings
    assert GEMINI_KEY not in warnings


# --------------------------------------------------------------------- native crops


def test_cap_crops_come_from_the_source_clip(tmp_path: Path) -> None:
    source_file(tmp_path / "clips", "p1-0.mov")
    stage = open_play(tmp_path, seen(100.0, "STEAL"), sources=tmp_path / "clips")

    result = stage.analyze()

    # One decoder cuts all crops of the player.
    (batch,) = stage.ffmpeg.batches
    assert stage.ffmpeg.crops == []
    assert batch["path"].name == "p1-0.mov"
    assert len(batch["times"]) > 1
    assert all(97.0 < time_sec < 103.0 for time_sec in batch["times"])
    x, y, width, height = batch["rect"]
    # The box of the player covers 5 % of the 3840 pixels, and the cap a part of it.
    assert 0.38 * 3840 < x < x + width < 0.47 * 3840
    assert 0.35 * 2160 < y < y + height < 0.52 * 2160
    (call,) = stage.resolver.calls
    # The fake FFmpeg paints every native crop in one color.
    assert all((crop.crop_bgr == 90).all() for crop in call["crops"])
    assert events_of(result, wp.STEAL)[0].match_lineup_id == lineup_id(1, 7)


def test_the_review_video_replaces_a_missing_source_clip(tmp_path: Path) -> None:
    stage = open_play(tmp_path, seen(100.0, "STEAL"))

    result = stage.analyze()

    assert stage.ffmpeg.crops == stage.ffmpeg.batches == []
    (call,) = stage.resolver.calls
    assert call["crops"]
    assert events_of(result, wp.STEAL)[0].has_crop_sheet


def test_a_source_clip_without_more_pixels_is_not_opened(tmp_path: Path) -> None:
    source_file(tmp_path / "clips", "p1-0.mov")
    stage = open_play(tmp_path, seen(100.0, "STEAL"), sources=tmp_path / "clips")
    segment = stage.project.stitch_state.segment_map.segments[0]
    segment.source_width, segment.source_height = 1920, 1080

    stage.analyze()

    assert stage.ffmpeg.crops == stage.ffmpeg.batches == []
    assert len(stage.resolver.calls) == 1


def test_a_track_over_two_clips_keeps_the_review_crops(tmp_path: Path) -> None:
    for name in ("p1-0.mov", "p1-1.mov"):
        source_file(tmp_path / "clips", name)
    stage = open_play(tmp_path, seen(100.0, "STEAL"), sources=tmp_path / "clips")
    stage.project = stage.project.with_stitch(
        segment_map=period_map((1, 100.0), (1, 500.0), folder=tmp_path / "clips")
    )
    stage.latest_project = stage.project

    stage.analyze()

    assert stage.ffmpeg.crops == stage.ffmpeg.batches == []


class CountingFFmpeg(FakeAnalysisFFmpeg):
    """Counts how many videos are decoded at the same time.

    After the first windows, the next ones stay open until Pass 2 wants a crop. So the crop always
    comes at a moment when all decoders are busy.
    """

    def __init__(self, decoders: int) -> None:
        super().__init__()
        self.peak = 0
        self.crop_wanted = threading.Event()
        self._crop_started = threading.Event()
        self._decoders = decoders
        self._running = 0
        self._lock = threading.Lock()

    @contextmanager
    def _decoder(self) -> Iterator[None]:
        with self._lock:
            self._running += 1
            self.peak = max(self.peak, self._running)
        time.sleep(0.01)
        try:
            yield
        finally:
            with self._lock:
                self._running -= 1

    def extract_window_frames(self, *args: Any, **options: Any) -> Any:
        with self._decoder():
            if len(self.windows) >= self._decoders and not self.crop_wanted.is_set():
                self.crop_wanted.wait(10.0)
                self._crop_started.wait(0.2)  # It only can if it does not need a free decoder.
            return super().extract_window_frames(*args, **options)

    def extract_cropped_frames(self, *args: Any, **options: Any) -> Any:
        with self._decoder():
            self._crop_started.set()
            return super().extract_cropped_frames(*args, **options)


@pytest.mark.parametrize("decoders", [1, 2])
def test_windows_and_native_crops_share_the_decoder_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decoders: int
) -> None:
    source_file(tmp_path / "clips", "p1-0.mov")
    ffmpeg = CountingFFmpeg(decoders)
    cut = StudioLoupe.crop_together

    def announced_cut(*args: Any) -> list[np.ndarray]:
        ffmpeg.crop_wanted.set()
        return cut(*args)

    monkeypatch.setattr(StudioLoupe, "crop_together", announced_cut)
    steals = [seen(10.0 * number, "STEAL") for number in range(1, 17)]
    stage = open_play(tmp_path, *steals, sources=tmp_path / "clips", ffmpeg=ffmpeg)
    stage.settings = app_settings(
        pass2_phase_a_max_concurrency=16, ffmpeg_extraction_max_concurrency=decoders
    )

    stage.analyze()

    assert 0 < ffmpeg.peak <= decoders
    assert len(ffmpeg.windows) == 16
    assert ffmpeg.crops == []
    # However many crops have to wait, none is refused and replaced by one of the review video.
    assert len(stage.resolver.calls) == 16
    crops = [crop.crop_bgr for call in stage.resolver.calls for crop in call["crops"]]
    assert all((crop == 90).all() for crop in crops)


# --------------------------------------------------------------------- options


@pytest.mark.parametrize(
    ("hint", "side", "source"),
    [(None, "home", "default_home_white"), ("white", "home", "hint"), ("blue", "guest", "hint")],
)
def test_the_user_can_tell_the_cap_colors(
    tmp_path: Path, hint: str | None, side: str, source: str
) -> None:
    stage = open_play(tmp_path, seen(100.0, "STEAL", "white"))

    result = stage.analyze(home_cap_color_hint=hint)

    (steal,) = events_of(result, wp.STEAL)
    assert steal.team_side == side
    assert result.draft.cap_colors.source == source


def test_a_single_team_project_only_gets_its_own_events(tmp_path: Path) -> None:
    stage = open_play(
        tmp_path,
        seen(100.0, "STEAL"),
        seen(130.0, "SHOT_SAVED", "blue"),
        studio_snapshot=studio_payload(guestLineup=[]),
    )

    result = stage.analyze()

    assert result.draft.single_team_side == "home"
    assert [event.event_definition_id for event in result.draft.events] == [wp.STEAL, wp.SAVE]
    assert {event.team_side for event in result.draft.events} == {"home"}


@pytest.mark.parametrize(("color", "expected"), [("white", "left"), ("blue", "right")])
def test_the_side_of_the_home_team_orients_the_match(
    tmp_path: Path, color: str, expected: str
) -> None:
    stage = open_play(tmp_path, seen(100.0, "STEAL", "white"))

    result = stage.analyze(home_cap_color_hint=color, period1_home_defended_side="left")

    # The white team stole the ball, whichever team that is.
    assert result.evidence.events[0].defended_side == expected


def test_an_unknown_side_is_reported(tmp_path: Path) -> None:
    result = open_play(tmp_path, seen(100.0, "STEAL")).analyze()

    warnings = result.draft.diagnostics.warnings
    assert any(text.startswith("ORIENTATION_UNRESOLVED") for text in warnings)


def test_the_goals_of_the_protocol_orient_the_match(tmp_path: Path) -> None:
    stage = protocol_match(tmp_path, seen(150.0, "SHOT_MISSED", "unknown", goal_side="right"))
    # The three goals of period 1.
    for goal in [event for event in stage.vision.events if event.action == "GOAL"][:3]:
        goal.goal_side = "right" if goal.acting_cap_color == "white" else "left"

    result = stage.analyze()

    (shot,) = events_of(result, wp.MISSED_SHOT)
    assert shot.team_side == "home"
    assert "ACTING_TEAM_DERIVED_FROM_GOAL_SIDE" in shot.review_reasons
    assert not any("ORIENTATION" in text for text in result.draft.diagnostics.warnings)


def test_an_outdated_review_video_is_mentioned(tmp_path: Path) -> None:
    stage = open_play(tmp_path, seen(100.0, "STEAL"))
    stage.project = stage.project.with_stitch(is_stale=True)

    result = stage.analyze()

    assert any("stitch and analyze" in text for text in result.draft.diagnostics.warnings)


# --------------------------------------------------------------------- running


def test_the_progress_never_goes_back(tmp_path: Path) -> None:
    stage = open_play(tmp_path, seen(100.0, "STEAL"), seen(130.0, "SHOT_BLOCKED"))

    stage.analyze()

    percents = [percent for _, percent in stage.progress]
    assert percents == sorted(percents)
    assert percents[-1] < 100
    stages = list(dict.fromkeys(name for name, _ in stage.progress))
    assert stages[:3] == ["loading_models", "probing_video", "pass1_chunking"]
    assert stages[3:5] == ["pass1_vlm", "aligning_protocol"]
    assert stages[-1] == "attribution"


@pytest.mark.parametrize(
    "stage_name", ["pass1_chunking", "aligning_protocol", "pass2_tracking", "attribution"]
)
def test_an_analysis_can_be_cancelled_at_any_stage(tmp_path: Path, stage_name: str) -> None:
    stage = open_play(tmp_path, *(seen(10.0 * n, "STEAL") for n in range(1, 12)))
    stage.on_progress = lambda name, _: stage.cancel_event.set() if name == stage_name else None

    with pytest.raises(RuntimeError, match="cancelled"):
        stage.analyze()


def test_a_project_without_a_review_video_cannot_be_analysed(tmp_path: Path) -> None:
    stage = open_play(tmp_path)
    stage.project = stage.project.with_stitch(segment_map=None)

    with pytest.raises(StudioReviewNotReadyError):
        stage.analyze()


def test_the_default_wiring_calls_nothing(tmp_path: Path) -> None:
    ffmpeg: Any = FakeAnalysisFFmpeg()

    ready = StudioAnalyzer.from_settings(app_settings(), ffmpeg)

    assert ready.unavailable_reason(StudioAnalyzeRequest()) is None
    assert ready.redact(f"bad {GEMINI_KEY}, bad roboflow-secret-key") == (
        "bad [REDACTED], bad [REDACTED]"
    )


@pytest.mark.parametrize(
    ("missing", "skip_pass2", "named"),
    [
        ("gemini_api_key", False, "GEMINI_API_KEY"),
        ("gemini_api_key", True, "GEMINI_API_KEY"),
        ("roboflow_api_key", False, "ROBOFLOW_API_KEY"),
        ("roboflow_api_key", True, None),
    ],
)
def test_a_missing_key_is_named_before_anything_runs(
    missing: str, skip_pass2: bool, named: str | None
) -> None:
    ffmpeg: Any = FakeAnalysisFFmpeg()
    settings = app_settings(detector_provider="roboflow", **{missing: " "})
    analyzer = StudioAnalyzer.from_settings(settings, ffmpeg)

    reason = analyzer.unavailable_reason(StudioAnalyzeRequest(skip_pass2=skip_pass2))

    assert (reason is None) if named is None else (named in reason)


def test_an_unusable_detector_fails_before_the_paid_pass(tmp_path: Path) -> None:
    class BrokenDetector(FakeDetector):
        def warmup(self) -> None:
            raise RuntimeError("missing.onnx was not found")

    stage = open_play(tmp_path, seen(100.0, "STEAL"))
    stage.load_detector = lambda _: BrokenDetector()

    with pytest.raises(RuntimeError, match="missing.onnx"):
        stage.analyze()

    assert stage.vision.prompts == {}


def test_a_missing_local_ocr_fails_before_the_paid_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "easyocr", None)
    stage = open_play(tmp_path, seen(100.0, "STEAL"))
    stage.settings = app_settings(cap_resolver_provider="local_ocr")
    stage.create_resolvers = build_cap_resolvers

    with pytest.raises(RuntimeError, match="easyocr is required"):
        stage.analyze()

    assert stage.vision.prompts == {}
