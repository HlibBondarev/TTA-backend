"""The closer look at protocol rows whose time is only estimated (#285)."""

from __future__ import annotations

import json
import logging
import math
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.protocol_support import CLEAN_ROWS, Row
from tests.studio_analysis_support import (
    GEMINI_KEY,
    FakeAnalysisFFmpeg,
    app_settings,
    film,
    match_periods,
    period_map,
    protocol_of,
    recordings_of,
    seen,
    vision_of,
)
from tests.test_studio_analyzer import Stage, open_play
from video_analyzer.gemini.resilience import (
    BreakerReason,
    GeminiCallBlockedError,
    GeminiJobScope,
    job_scope,
)
from video_analyzer.media.ffmpeg_client import FFmpegCancelledError, FFmpegClient, VideoChunk
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.studio.aligned_match import PlacedRow, Placement
from video_analyzer.studio.draft_models import StudioReviewReason
from video_analyzer.studio.protocol_refiner import (
    REFINED_CODES,
    TIMING_KEY,
    ClipWindow,
    ProtocolRefiner,
    RefinementJob,
    RefinementOptions,
    RefinementReport,
    build_row_prompt,
    clip_windows,
)
from video_analyzer.studio.row_locator import BaseRowLocator, GeminiRowLocator, RowSighting

MATCHED, ESTIMATED, OUTSIDE = Placement.MATCHED, Placement.INTERPOLATED, Placement.OUTSIDE
PERIODS = match_periods((1, 600.0), (2, 600.0))
FPS = 4.0
BOX = [0.4, 0.4, 0.5, 0.6]

type Placed = tuple[Row, Placement, float | None]
type Answer = Callable[[ClipWindow, str], RowSighting]


def _rows(*items: Placed) -> list[PlacedRow]:
    events = protocol_of([row for row, _, _ in items]).events
    return [
        PlacedRow(event, placement, time_sec)
        for event, (_, placement, time_sec) in zip(events, items, strict=True)
    ]


def _exclusion(clock: str, time_sec: float, color: str = "white", cap: int = 5) -> Placed:
    return (1, clock, color, cap, "В"), ESTIMATED, time_sec


def _usage() -> GeminiTokenUsage:
    return GeminiTokenUsage(
        call_count=1, prompt_tokens=100, candidates_tokens=10, total_tokens=110, model_name="fast"
    )


class ClipFFmpeg:
    """Writes the borders of a clip instead of the clip."""

    def __init__(self) -> None:
        self.clips: list[tuple[float, float]] = []
        self.paths: list[Path] = []
        self.error: Exception | None = None

    def cut_verification_clip(
        self,
        mezzanine_path: Path,
        center_sec: float,
        pre_sec: float,
        post_sec: float,
        out_path: Path,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        assert mezzanine_path.name == "mezzanine.mp4"
        if self.error is not None:
            raise self.error
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps([center_sec - pre_sec, center_sec + post_sec]))
        self.clips.append((center_sec - pre_sec, center_sec + post_sec))
        self.paths.append(out_path)
        return out_path


class ScriptedLocator(BaseRowLocator):
    """Answers from the borders of the clip and the prompt."""

    model_name = "fast"

    def __init__(self, answer: Answer) -> None:
        self.answer = answer
        self.prompts: list[str] = []
        self.rates: list[float] = []

    def locate(
        self, clip: bytes, fps: float, prompt: str, usages: list[GeminiTokenUsage]
    ) -> RowSighting:
        self.prompts.append(prompt)
        self.rates.append(fps)
        usages.append(_usage())
        return self.answer(ClipWindow(0, *json.loads(clip)), prompt)

    def redact(self, text: str) -> str:
        return text.replace(GEMINI_KEY, "***")


def _found(time_sec: float, confidence: float = 0.9, **values: Any) -> Answer:
    """Return the answer that the incident happened at a time of the video."""
    return lambda clip, _: RowSighting(
        found=True, offset_sec=time_sec - clip.start_sec, confidence=confidence, **values
    )


def _nothing(*_: Any) -> RowSighting:
    """Answer that the clip does not show the incident."""
    return RowSighting(found=False)


def _by_cap(**answers: Answer) -> Answer:
    """Return the answer for the cap number that the prompt asks for, as in ``cap_5=...``."""

    def answer(clip: ClipWindow, prompt: str) -> RowSighting:
        (chosen,) = (
            item
            for name, item in answers.items()
            if f"cap number {name.removeprefix('cap_')}:" in prompt
        )
        return chosen(clip, prompt)

    return answer


class Look:
    """One closer look and everything that takes part in it."""

    def __init__(self, tmp_path: Path, answer: Answer, **options: Any) -> None:
        self.ffmpeg = ClipFFmpeg()
        self.locator = ScriptedLocator(answer)
        self.cancel_event = threading.Event()
        self._options = RefinementOptions(**options)
        self._work_dir = tmp_path

    def at(self, rows: list[PlacedRow]) -> RefinementReport:
        ffmpeg: Any = self.ffmpeg
        job = RefinementJob(
            self._work_dir / "mezzanine.mp4", FPS, PERIODS, self._work_dir, self.cancel_event
        )
        return ProtocolRefiner(ffmpeg, self.locator, self._options).refine(rows, job)


def _windows(rows: Sequence[PlacedRow], half_window_sec: float = 25.0) -> list[tuple[float, float]]:
    return [
        (window.start_sec, window.end_sec)
        for window in clip_windows(rows, PERIODS, half_window_sec)
    ]


# --------------------------------------------------------------------- what a look changes


def test_a_found_row_gets_its_exact_time_and_its_box(tmp_path: Path) -> None:
    rows = _rows(_exclusion("5:00", 300.0))
    look = Look(tmp_path, _found(287.25, actor_bbox_normalized=BOX))

    report = look.at(rows)

    (row,) = rows
    assert (row.placement, row.video_time_sec, row.bbox) == (MATCHED, 287.25, BOX)
    assert look.ffmpeg.clips == [(275.0, 325.0)]
    assert look.locator.rates == [FPS]
    assert (report.refined_count, report.model_name, report.warnings) == (1, "fast", [])
    assert report.usages == [_usage()]
    assert report.timings_sec[TIMING_KEY] >= 0
    # The clips are not needed any more.
    assert not any(path.exists() for path in look.ffmpeg.paths)


@pytest.mark.parametrize("box", [[0.5, 0.5, 0.4, 0.6], [0.1, 0.2], None])
def test_a_useless_box_does_not_spoil_the_time(tmp_path: Path, box: list[float] | None) -> None:
    rows = _rows(_exclusion("5:00", 300.0))

    Look(tmp_path, _found(310.0, actor_bbox_normalized=box)).at(rows)

    assert (rows[0].placement, rows[0].video_time_sec, rows[0].bbox) == (MATCHED, 310.0, None)


@pytest.mark.parametrize(
    "answer",
    [
        {"found": False, "offset_sec": 10.0, "confidence": 0.99},
        {"found": True, "offset_sec": None, "confidence": 0.99},
        {"found": True, "offset_sec": 10.0, "confidence": 0.64},
        {"found": True, "offset_sec": -0.1, "confidence": 0.99},
        {"found": True, "offset_sec": 50.1, "confidence": 0.99},
        {"found": True, "offset_sec": math.nan, "confidence": 0.99},
    ],
)
def test_an_answer_that_is_not_good_enough_changes_nothing(
    tmp_path: Path, answer: dict[str, Any]
) -> None:
    rows = _rows(_exclusion("5:00", 300.0))
    before = list(rows)

    report = Look(tmp_path, lambda *_: RowSighting(**answer)).at(rows)

    assert rows == before
    assert report.refined_count == 0
    assert len(report.usages) == 1


@pytest.mark.parametrize("offset_sec", [0.0, 50.0])
def test_the_borders_and_the_lowest_confidence_still_count(
    tmp_path: Path, offset_sec: float
) -> None:
    rows = _rows(_exclusion("5:00", 300.0))
    sighting = RowSighting(found=True, offset_sec=offset_sec, confidence=0.65)

    Look(tmp_path, lambda *_: sighting).at(rows)

    assert rows[0].video_time_sec == 275.0 + offset_sec


def test_only_estimated_fouls_penalties_and_timeouts_are_looked_for(tmp_path: Path) -> None:
    rows = _rows(
        ((1, "7:00", "white", 5, "В"), MATCHED, 60.0),
        ((1, "6:00", "white", 5, "Г"), ESTIMATED, 140.0),
        ((1, "5:00", None, 5, "В"), ESTIMATED, 220.0),
        ((1, "4:00", "white", 5, "В"), OUTSIDE, None),
    )
    before = list(rows)

    report = Look(tmp_path, _found(100.0)).at(rows)

    assert rows == before
    assert report == RefinementReport()


@pytest.mark.parametrize(
    ("code", "question"),
    [
        ("В", "excludes the player in a BLUE cap with cap number 7: a LONG whistle"),
        ("П", "the player in a BLUE cap with cap number 7 commits a foul in front of the own goal"),
        ("НР", "the player in a BLUE cap with cap number 7 takes a penalty throw"),
        ("ВЗ", "for the rest of the match"),
        ("БЗ", "for the rest of the match"),
        ("ЧК", "for the rest of the match"),
        ("ТА", "The team in BLUE caps takes a timeout"),
    ],
)
def test_every_kind_of_row_has_its_own_question(code: str, question: str) -> None:
    (row,) = _rows(((1, "5:00", "blue", None if code == "ТА" else 7, code), ESTIMATED, 300.0))

    prompt = build_row_prompt(row, ClipWindow(0, 280.0, 325.0))

    assert row.row.action_code in REFINED_CODES
    assert question in prompt
    assert "45.0 seconds long" in prompt
    assert "near 20.0 seconds" in prompt


def test_a_row_without_a_cap_number_is_looked_for_by_its_color() -> None:
    (row,) = _rows(((1, "5:00", "blue", None, "В"), ESTIMATED, 300.0))

    assert "the player in a BLUE cap:" in build_row_prompt(row, ClipWindow(0, 280.0, 325.0))


# --------------------------------------------------------------------- where to look


def test_a_clip_never_leaves_its_period() -> None:
    rows = _rows(
        _exclusion("7:55", 5.0),
        _exclusion("0:05", 595.0),
        ((2, "7:55", "white", 5, "В"), ESTIMATED, 605.0),
    )

    assert _windows(rows) == [(0.0, 30.0), (570.0, 600.0), (600.0, 630.0)]


def test_a_clip_ends_before_a_neighbor_whose_time_is_known() -> None:
    rows = _rows(
        ((1, "5:30", "blue", 2, "Г"), MATCHED, 290.0),
        _exclusion("5:00", 300.0),
        # The time of this goal is certain, only its team was not.
        ((1, "4:50", "blue", 3, "Г"), ESTIMATED, 312.0),
    )

    assert _windows(rows) == [(291.0, 311.0)]


def test_rows_of_one_clean_time_may_happen_at_once() -> None:
    rows = _rows(
        ((1, "5:06", "white", 9, "П"), ESTIMATED, 300.0),
        ((1, "5:06", "blue", 9, "Г"), MATCHED, 310.0),
    )

    assert _windows(rows) == [(275.0, 310.0)]


def test_there_is_no_look_without_room_between_the_neighbors() -> None:
    rows = _rows(
        ((1, "5:30", "blue", 2, "Г"), MATCHED, 298.0),
        _exclusion("5:00", 300.0),
        ((1, "4:50", "blue", 3, "Г"), MATCHED, 301.5),
    )

    assert _windows(rows) == []


def test_two_estimates_do_not_limit_each_other() -> None:
    rows = _rows(_exclusion("5:00", 300.0), _exclusion("4:50", 312.0))

    assert _windows(rows, 10.0) == [(290.0, 310.0), (302.0, 322.0)]


# --------------------------------------------------------------------- the order of the protocol


def test_the_more_certain_of_two_contradicting_answers_wins(tmp_path: Path) -> None:
    rows = _rows(_exclusion("5:00", 300.0), _exclusion("4:50", 312.0, cap=6))
    look = Look(tmp_path, _by_cap(cap_5=_found(320.0, 0.7), cap_6=_found(305.0, 0.9)))

    report = look.at(rows)

    first, second = rows
    assert (second.placement, second.video_time_sec) == (MATCHED, 305.0)
    # The other row keeps its estimate, which lies before the row that was found.
    assert (first.placement, first.video_time_sec) == (ESTIMATED, 300.0)
    assert report.refined_count == 1
    (warning,) = report.warnings
    assert "Ignored 320.0s for protocol row 1" in warning


def test_an_estimate_makes_way_for_a_row_that_was_found(tmp_path: Path) -> None:
    rows = _rows(_exclusion("5:00", 300.0), _exclusion("4:50", 312.0, cap=6))
    look = Look(tmp_path, _by_cap(cap_5=_nothing, cap_6=_found(295.0)))

    look.at(rows)

    assert [row.video_time_sec for row in rows] == [294.0, 295.0]
    assert [row.placement for row in rows] == [ESTIMATED, MATCHED]


@pytest.mark.parametrize(
    ("first", "second", "cap", "found_sec"),
    [
        pytest.param(("7:58", 2.0), ("7:55", 5.0), "cap_3", 0.5, id="start of the video"),
        pytest.param(("0:05", 595.0), ("0:02", 598.0), "cap_2", 599.5, id="end of the period"),
    ],
)
def test_a_row_is_not_moved_where_others_would_leave_the_period(
    tmp_path: Path, first: tuple[str, float], second: tuple[str, float], cap: str, found_sec: float
) -> None:
    rows = _rows(_exclusion(*first, cap=2), _exclusion(*second, cap=3))
    before = list(rows)
    answers = {"cap_2": _nothing, "cap_3": _nothing} | {cap: _found(found_sec)}

    report = Look(tmp_path, _by_cap(**answers)).at(rows)

    assert rows == before
    assert report.refined_count == 0
    (warning,) = report.warnings
    assert f"Ignored {found_sec}s for protocol row" in warning


def test_a_row_is_not_moved_before_the_start_of_a_later_period(tmp_path: Path) -> None:
    rows = _rows(
        ((2, "7:58", "white", 2, "В"), ESTIMATED, 602.0),
        ((2, "7:55", "white", 3, "В"), ESTIMATED, 605.0),
    )

    report = Look(tmp_path, _by_cap(cap_2=_nothing, cap_3=_found(600.5))).at(rows)

    assert [row.video_time_sec for row in rows] == [602.0, 605.0]
    assert report.refined_count == 0


@pytest.mark.parametrize(
    ("time_sec", "expected"),
    [
        pytest.param(101.0, [100.0, 103.0, 106.0, 110.0], id="no room for the other row"),
        pytest.param(103.0, [100.0, 102.0, 103.0, 110.0], id="room for the other row"),
    ],
)
def test_a_found_row_leaves_room_for_an_estimate_before_it(
    tmp_path: Path, time_sec: float, expected: list[float]
) -> None:
    rows = _rows(
        ((1, "6:40", "blue", 9, "Г"), MATCHED, 100.0),
        _exclusion("6:35", 103.0, cap=2),
        _exclusion("6:32", 106.0, cap=3),
        ((1, "6:28", "blue", 9, "Г"), MATCHED, 110.0),
    )

    report = Look(tmp_path, _by_cap(cap_2=_nothing, cap_3=_found(time_sec))).at(rows)

    assert [row.video_time_sec for row in rows] == expected
    assert report.refined_count == int(time_sec == 103.0)
    assert len(report.warnings) == 1 - report.refined_count


def test_estimates_that_make_way_do_not_push_each_other_aside(tmp_path: Path) -> None:
    rows = _rows(
        ((1, "6:40", "blue", 9, "Г"), MATCHED, 100.0),
        _exclusion("6:36", 104.0, cap=2),
        _exclusion("6:34", 105.0, cap=3),
        _exclusion("6:32", 106.0, cap=4),
    )
    look = Look(tmp_path, _by_cap(cap_2=_nothing, cap_3=_nothing, cap_4=_found(103.2)))

    look.at(rows)

    assert [row.video_time_sec for row in rows] == [100.0, 101.2, 102.2, 103.2]


def test_chronology_is_never_inverted(tmp_path: Path) -> None:
    """Whatever the model says about many rows, they stay in the order of the protocol."""
    clocks = [f"{minute}:{second:02d}" for minute in (6, 5, 4) for second in (50, 30, 10)]
    items = [_exclusion(clock, 100.0 + 12.0 * i, cap=i + 2) for i, clock in enumerate(clocks)]
    answers = {
        f"cap_{i + 2}": _found(100.0 + 12.0 * i + (20.0 if i % 2 else -18.0), 0.7 + 0.03 * (i % 4))
        for i in range(len(clocks))
    }
    rows = _rows(*items)

    report = Look(tmp_path, _by_cap(**answers), max_concurrency=4).at(rows)

    times = [row.video_time_sec or 0.0 for row in rows]
    assert times == sorted(times)
    assert 0 < report.refined_count < len(rows)


# --------------------------------------------------------------------- limits and failures


def test_the_number_of_looks_is_limited(tmp_path: Path) -> None:
    rows = _rows(*(_exclusion(f"{7 - i}:00", 100.0 * (i + 1), cap=i + 2) for i in range(4)))
    look = Look(tmp_path, lambda *_: RowSighting(found=False), max_rows=2)

    report = look.at(rows)

    assert len(look.locator.prompts) == 2
    (warning,) = report.warnings
    assert "2 of 4 protocol rows" in warning


@pytest.mark.parametrize("source", ["model", "ffmpeg"])
def test_an_error_keeps_the_estimate_and_hides_the_api_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, source: str
) -> None:
    error = RuntimeError(f"bad request with {GEMINI_KEY}")

    def fail(*_: Any) -> RowSighting:
        raise error

    rows = _rows(_exclusion("5:00", 300.0))
    before = list(rows)
    look = Look(tmp_path, fail)
    look.ffmpeg.error = error if source == "ffmpeg" else None

    with caplog.at_level(logging.WARNING):
        report = look.at(rows)

    assert rows == before
    (warning,) = report.warnings
    assert "Could not look for protocol row 1: bad request with ***" in warning
    assert GEMINI_KEY not in caplog.text
    assert "protocol row 1" in caplog.text


def test_an_unavailable_model_is_not_asked_again_and_again(tmp_path: Path) -> None:
    def fail(*_: Any) -> RowSighting:
        raise TimeoutError("timed out")

    rows = _rows(*(_exclusion(f"{7 - i}:00", 70.0 * (i + 1), cap=i + 2) for i in range(6)))
    look = Look(tmp_path, fail)

    report = look.at(rows)

    assert len(look.locator.prompts) == 3
    assert report.warnings[-1] == "Stopped looking for protocol rows after 3 failures."


def test_a_spent_budget_ends_the_search_at_once(tmp_path: Path) -> None:
    def refuse(*_: Any) -> RowSighting:
        raise GeminiCallBlockedError("protocol_refiner", BreakerReason.BUDGET_EXCEEDED)

    rows = _rows(_exclusion("5:00", 300.0), _exclusion("3:00", 450.0))
    before = list(rows)
    look = Look(tmp_path, refuse)

    report = look.at(rows)

    assert rows == before
    assert len(look.locator.prompts) == 1
    assert report.warnings == ["Stopped looking for protocol rows (budget_exceeded)."]


def test_a_cancelled_analysis_does_not_go_on(tmp_path: Path) -> None:
    look = Look(tmp_path, _found(300.0))
    look.cancel_event.set()
    rows = _rows(_exclusion("5:00", 300.0))

    with pytest.raises(FFmpegCancelledError):
        look.at(rows)
    assert look.locator.prompts == []


def test_a_cancelled_cut_is_no_failure(tmp_path: Path) -> None:
    look = Look(tmp_path, _found(300.0))
    look.ffmpeg.error = FFmpegCancelledError("cancelled")
    rows = _rows(_exclusion("5:00", 300.0))

    with pytest.raises(FFmpegCancelledError):
        look.at(rows)


# --------------------------------------------------------------------- Gemini


class FakeModels:
    """Records the requests and returns the scripted response."""

    def __init__(self, response: Any) -> None:
        self.response = response
        self.requests: list[dict[str, Any]] = []

    def generate_content(self, **request: Any) -> Any:
        self.requests.append(request)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _response(text: str | None = None, parsed: Any = None) -> SimpleNamespace:
    usage = SimpleNamespace(
        prompt_token_count=1000,
        candidates_token_count=50,
        thoughts_token_count=0,
        cached_content_token_count=0,
        total_token_count=1050,
    )
    return SimpleNamespace(text=text, parsed=parsed, usage_metadata=usage)


def _ask(response: Any, **settings: Any) -> tuple[Any, FakeModels, list[GeminiTokenUsage]]:
    models, usages = FakeModels(response), []
    locator = GeminiRowLocator.from_settings(
        app_settings(gemini_max_retries=0, **settings), SimpleNamespace(models=models)
    )
    with job_scope(GeminiJobScope()):
        try:
            answer: Any = locator.locate(b"clip", FPS, "What happened?", usages)
        except Exception as exc:
            answer = exc
    return answer, models, usages


ANSWER = {"found": True, "offset_sec": 12.5, "confidence": 0.8}


@pytest.mark.parametrize(
    "response",
    [
        _response(text=json.dumps(ANSWER)),
        _response(parsed=ANSWER),
        _response(parsed=RowSighting(**ANSWER)),
    ],
)
def test_the_fast_model_watches_the_clip_at_its_own_rate(response: Any) -> None:
    answer, models, usages = _ask(response)

    assert answer == RowSighting(**ANSWER)
    (request,) = models.requests
    clip, prompt = request["contents"]
    assert request["model"] == "gemini-3.8-flash"
    assert (clip.inline_data.data, clip.inline_data.mime_type) == (b"clip", "video/mp4")
    assert clip.video_metadata.fps == FPS
    assert prompt == "What happened?"
    config = request["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_schema.required == ["found", "offset_sec", "confidence"]
    assert config.thinking_config.thinking_level.value == "LOW"
    (usage,) = usages
    assert (usage.model_name, usage.total_tokens) == ("gemini-3.8-flash", 1050)


@pytest.mark.parametrize("text", [None, " ", "not json", '{"found": true, "confidence": 7}'])
def test_an_unusable_answer_is_an_error_but_it_is_paid_for(text: str | None) -> None:
    answer, _, usages = _ask(_response(text=text))

    assert isinstance(answer, RuntimeError | ValueError)
    assert len(usages) == 1


def test_a_failed_request_never_shows_the_api_key() -> None:
    answer, _, usages = _ask(ValueError(f"key {GEMINI_KEY} is invalid"))
    locator = GeminiRowLocator.from_settings(app_settings())

    assert isinstance(answer, Exception)
    assert GEMINI_KEY not in locator.redact(str(answer))
    assert usages == []


@pytest.mark.parametrize(
    ("settings", "model", "thinking_level"),
    [
        ({}, "gemini-3.8-flash", "LOW"),
        (
            {"gemini_verifier_fast_model": None, "gemini_pass2_model": "gemini-4-hydrogen"},
            "gemini-4-hydrogen",
            "LOW",
        ),
        ({"gemini_verifier_fast_model": "gemini-3.5-flash-lite"}, "gemini-3.5-flash-lite", None),
    ],
)
def test_the_model_follows_the_settings(
    settings: dict[str, Any], model: str, thinking_level: str | None
) -> None:
    resolved = app_settings(**settings)

    assert GeminiRowLocator.from_settings(resolved).model_name == model
    assert resolved.resolved_protocol_refiner_thinking_level == thinking_level


@pytest.mark.parametrize(
    "settings", [{"studio_protocol_refinement_enabled": False}, {"gemini_api_key": " "}]
)
def test_the_closer_look_can_be_switched_off(settings: dict[str, Any]) -> None:
    ffmpeg: Any = ClipFFmpeg()

    assert ProtocolRefiner.from_settings(app_settings(**settings), ffmpeg) is None
    assert ProtocolRefiner.from_settings(app_settings(), ffmpeg) is not None


# --------------------------------------------------------------------- in an analysis


class MezzanineFFmpeg(FakeAnalysisFFmpeg):
    """Leaves the small copy of the video behind, like the real client, and cuts clips from it."""

    def __init__(self) -> None:
        super().__init__()
        self.clips: list[tuple[float, float]] = []

    def create_pass1_chunks(self, *args: Any, **options: Any) -> list[VideoChunk]:
        mezzanine = FFmpegClient.mezzanine_path(options["output_dir"])
        mezzanine.parent.mkdir(parents=True, exist_ok=True)
        mezzanine.write_bytes(b"mezzanine")
        return super().create_pass1_chunks(*args, **options)

    def extract_frame_at(self, *_: Any, **__: Any) -> None:
        """Show nothing to the detector of the line-up at a swim-off."""

    def cut_verification_clip(self, **options: Any) -> Path:
        path: Path = options["out_path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        borders = (options["center_sec"], options["center_sec"] + options["post_sec"])
        self.clips.append(borders)
        path.write_text(json.dumps(borders))
        return path


def _overlooked_exclusion(tmp_path: Path, ffmpeg: FakeAnalysisFFmpeg) -> tuple[Stage, float]:
    """Return a match in which Pass 1 misses one exclusion, and when that one happened."""
    filmed = film(CLEAN_ROWS, lead_sec=6.0)
    vision = vision_of(filmed)
    missed = next(event for event in vision.events if event.action == "EXCLUSION")
    vision.events.remove(missed)
    stage = Stage(
        tmp_path,
        vision,
        period_map(*recordings_of(filmed)),
        ffmpeg=ffmpeg,
        protocol=protocol_of(CLEAN_ROWS),
    )
    return stage, missed.time_sec


def _estimated(result: Any) -> list[Any]:
    reason = StudioReviewReason.PROTOCOL_TIME_INTERPOLATED.value
    return [event for event in result.draft.events if reason in event.review_reasons]


def test_an_analysis_finds_a_row_that_pass_1_overlooked(tmp_path: Path) -> None:
    ffmpeg = MezzanineFFmpeg()
    stage, truth = _overlooked_exclusion(tmp_path, ffmpeg)
    locator = ScriptedLocator(_found(truth))
    clips: Any = ffmpeg
    stage.refiner = ProtocolRefiner(clips, locator, RefinementOptions())

    result = stage.analyze()

    counts = result.draft.diagnostics
    assert _estimated(result) == []
    assert any(
        event.source == "protocol" and event.video_time_sec == pytest.approx(truth)
        for event in result.draft.events
    )
    ((start_sec, end_sec),) = ffmpeg.clips
    assert start_sec <= truth <= end_sec
    assert (counts.protocol_refined_count, counts.protocol_interpolated_count) == (1, 0)
    assert TIMING_KEY in counts.timings_sec
    usage = counts.gemini_usage
    assert usage.verifier.usage.call_count == 1
    assert usage.total.call_count == (
        usage.pass1.usage.call_count + usage.pass2.usage.call_count + 1
    )


def test_a_failed_look_does_not_stop_the_analysis(tmp_path: Path) -> None:
    def fail(*_: Any) -> RowSighting:
        raise TimeoutError("timed out")

    ffmpeg = MezzanineFFmpeg()
    stage, _ = _overlooked_exclusion(tmp_path, ffmpeg)
    clips: Any = ffmpeg
    stage.refiner = ProtocolRefiner(clips, ScriptedLocator(fail), RefinementOptions())

    result = stage.analyze()

    assert _estimated(result)
    assert result.draft.diagnostics.protocol_refined_count == 0
    assert any("Could not look for" in text for text in result.draft.diagnostics.warnings)


@pytest.mark.parametrize("has_protocol", [True, False])
def test_there_is_no_look_without_a_protocol_or_the_small_video(
    tmp_path: Path, has_protocol: bool
) -> None:
    ffmpeg = FakeAnalysisFFmpeg() if has_protocol else MezzanineFFmpeg()
    if has_protocol:
        stage, _ = _overlooked_exclusion(tmp_path, ffmpeg)
    else:
        stage = open_play(tmp_path, seen(100.0, "STEAL"), ffmpeg=ffmpeg)
    locator = ScriptedLocator(_found(100.0))
    clips: Any = ffmpeg
    stage.refiner = ProtocolRefiner(clips, locator, RefinementOptions())

    counts = stage.analyze().draft.diagnostics

    assert locator.prompts == []
    assert counts.protocol_refined_count == 0
    assert TIMING_KEY not in counts.timings_sec
