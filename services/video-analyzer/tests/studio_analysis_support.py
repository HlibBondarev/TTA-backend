"""Shared builders and fakes of the dual-team analysis tests (#279)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import numpy as np

from tests.cap_ocr_support import gemini_reply
from tests.protocol_support import (
    FakeProtocolParser,
    Row,
    image_base64,
    sheet_payload,
    studio_snapshot,
)
from tests.studio_support import (
    FakeFFmpeg,
    create_request,
    make_clip,
    make_segment,
    make_segment_map,
)
from tests.support import load_sample_snapshot
from video_analyzer.config import Settings
from video_analyzer.detectors.base import BaseObjectDetector, CanonicalRole, Detection
from video_analyzer.media.ffmpeg_client import ExtractedFrame, FFmpegClient, VideoChunk
from video_analyzer.pass1.models import GoalSide, Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass2.cap_resolver import (
    BaseCapResolver,
    CapResolutionResult,
    cap_result_from_raw_response,
)
from video_analyzer.pass2.crop_selector import SelectedCrops
from video_analyzer.pipeline.orientation import MatchOrientation, OrientationSource
from video_analyzer.schemas.draft import DraftPlayerPresence, GeminiTokenUsage, TimeAnchorType
from video_analyzer.schemas.request import MatchStudioSnapshot, RuntimeHints
from video_analyzer.sport.context import AnalysisContext, build_analysis_context
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import StoppageReason
from video_analyzer.studio.dual_vision import (
    AnchorObservation,
    BaseDualPass1Analyzer,
    PhysicalChunkResult,
    PhysicalObservation,
)
from video_analyzer.studio.match_clock import MatchPeriods
from video_analyzer.studio.pass1_dual import PhysicalTimeline
from video_analyzer.studio.physical_actions import (
    ACTION_RULES,
    PhysicalAction,
    PhysicalEvent,
)
from video_analyzer.studio.project_models import StudioProject, StudioSegmentMap
from video_analyzer.studio.protocol_models import (
    CapColor,
    ProtocolParseRequest,
    ProtocolParseResponse,
    ProtocolUnplacedRosterHint,
)

GEMINI_KEY = "gemini-secret-key"
ROBOFLOW_KEY = "roboflow-secret-key"

PERIOD_START = TimeAnchorType.PERIOD_START
PERIOD_END = TimeAnchorType.PERIOD_END
STOPPAGE_START = TimeAnchorType.STOPPAGE_START
STOPPAGE_END = TimeAnchorType.STOPPAGE_END

ACTOR_BOX = [0.4, 0.4, 0.45, 0.5]
OTHER_BOX = [0.5, 0.4, 0.55, 0.5]


def app_settings(**overrides: Any) -> Settings:
    """Return service settings with fake API keys."""
    values = {
        "internal_api_key": "secret-test-key",
        "gemini_api_key": GEMINI_KEY,
        "roboflow_api_key": ROBOFLOW_KEY,
    }
    return Settings(_env_file=None, **(values | overrides))


def period_map(*recordings: tuple[int, float], folder: Path | str = "C:/match") -> StudioSegmentMap:
    """Return the map of a review video made of ``(period, duration)`` recordings."""
    segments, start = [], 0.0
    orders: dict[int, int] = {}
    for index, (period, duration) in enumerate(recordings):
        order = orders.get(period, 0)
        orders[period] = order + 1
        clip = make_clip(Path(folder) / f"p{period}-{order}.mov", period, order)
        segments.append(make_segment(clip, start, start + duration, index))
        start += duration
    return make_segment_map(*segments)


def match_periods(*recordings: tuple[int, float]) -> MatchPeriods:
    return MatchPeriods(period_map(*recordings))


def studio_project(**overrides: Any) -> StudioProject:
    """Return a project of the sample match that no store knows."""
    content = create_request(**overrides)
    now = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
    return StudioProject(
        **{name: getattr(content, name) for name in type(content).model_fields},
        project_id=uuid4(),
        match_id=content.studio_snapshot.match.id,
        created_at=now,
        updated_at=now,
    )


def studio_context(hints: RuntimeHints | None = None) -> AnalysisContext:
    """Return a context with the event catalog of the sample match."""
    return build_analysis_context(load_sample_snapshot(), hints or RuntimeHints())


def catalog_by_id(
    context: AnalysisContext | None = None,
) -> dict[EventDefinitionId, EventDefinition]:
    return {
        definition.event_definition_id: definition
        for definition in (context or studio_context()).event_catalog
    }


def seen(time_sec: float, action: str, color: str = "white", **values: Any) -> PhysicalObservation:
    """Return an action at a time of the review video (not of a chunk)."""
    defaults: dict[str, Any] = {"confidence": 0.9, "actor_bbox_normalized": ACTOR_BOX}
    return PhysicalObservation(
        time_sec=time_sec, action=action, acting_cap_color=color, **(defaults | values)
    )


def heard(
    time_sec: float, kind: TimeAnchorType, reason: StoppageReason | None = None, **values: Any
) -> AnchorObservation:
    """Return a time anchor at a time of the review video (not of a chunk)."""
    return AnchorObservation(
        time_sec=time_sec, type=kind, stoppage_reason=reason, **({"confidence": 0.9} | values)
    )


def anchor(
    time_sec: float,
    kind: TimeAnchorType,
    period: int = 1,
    reason: StoppageReason | None = None,
    **values: Any,
) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(
        video_time_sec=time_sec,
        period_number=period,
        type=kind,
        stoppage_reason=reason,
        **({"confidence": 0.9} | values),
    )


class FakeVision(BaseDualPass1Analyzer):
    """Answers every chunk with the scripted observations that it shows."""

    def __init__(
        self,
        events: Iterable[PhysicalObservation] = (),
        anchors: Iterable[AnchorObservation] = (),
        directions: Sequence[str] = (),
        error: Exception | None = None,
    ) -> None:
        self.events = list(events)
        self.anchors = list(anchors)
        self.directions = directions
        self.error = error
        self.prompts: dict[int, str] = {}
        self.missing: str | None = None

    @property
    def unavailable_reason(self) -> str | None:
        return self.missing

    def analyze(self, chunk: VideoChunk, prompt: str) -> PhysicalChunkResult:
        self.prompts[chunk.index] = prompt
        if self.error is not None:
            raise self.error
        direction = self.directions[chunk.index] if chunk.index < len(self.directions) else None
        return PhysicalChunkResult(
            white_attack_direction=direction or "unknown",
            physical_events=_inside(self.events, chunk),
            time_anchors=_inside(self.anchors, chunk),
            token_usage=GeminiTokenUsage(
                call_count=1, prompt_tokens=1000, candidates_tokens=0, total_tokens=1000
            ),
        )


def _inside(observations: Iterable[Any], chunk: VideoChunk) -> list[Any]:
    return [
        item.model_copy(update={"time_sec": round(item.time_sec - chunk.start_sec, 3)})
        for item in observations
        if chunk.start_sec <= item.time_sec < chunk.end_sec
    ]


class FakeAnalysisFFmpeg(FakeFFmpeg):
    """Also cuts chunks and extracts frames, without any video."""

    def __init__(self) -> None:
        super().__init__()
        self.windows: list[float] = []
        self.chunks: list[VideoChunk] = []
        # Tells the latest analysis to stop.
        self.cancel_event = threading.Event()

    def create_pass1_chunks(
        self,
        video_path: Path,
        probe: Any,
        output_dir: Path,
        chunk_duration_sec: int,
        overlap_sec: int,
        cancel_event: threading.Event,
        **options: Any,
    ) -> list[VideoChunk]:
        self.chunk_sources = [video_path]
        self.cancel_event = cancel_event
        windows = FFmpegClient.compute_chunk_windows(
            probe.duration_sec, chunk_duration_sec, overlap_sec
        )
        self.chunks = [
            VideoChunk(
                index, start, end, output_dir / f"chunk{index}.mp4", options["mezzanine_fps"]
            )
            for index, (start, end) in enumerate(windows)
        ]
        return self.chunks

    def extract_window_frames(
        self, video_path: Path, center_sec: float, **options: Any
    ) -> list[ExtractedFrame]:
        """Return five gray review frames around a moment."""
        self.windows.append(center_sec)
        noise = _noise(options["frame_width"], options["frame_height"])
        return [
            ExtractedFrame(index, round(center_sec + 0.25 * (index - 2), 3), noise)
            for index in range(5)
        ]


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


@lru_cache
def _noise(width: int, height: int) -> np.ndarray:
    """Return a frame with enough detail for the sharpness checks."""
    return np.random.default_rng(1).integers(60, 200, (height, width, 3), dtype=np.uint8)


class FakeDetector(BaseObjectDetector):
    """Sees one player of each team at the places that ``seen`` and ``physical`` use."""

    def detect(self, frame_bgr: np.ndarray) -> list[Detection]:
        height, width = frame_bgr.shape[:2]
        return [
            Detection(
                (box[0] * width, box[1] * height, box[2] * width, box[3] * height),
                0.95,
                CanonicalRole.PLAYER,
                name,
            )
            for box, name in ((ACTOR_BOX, "White Player"), (OTHER_BOX, "Blue Player"))
        ]

    def provider_info(self) -> dict[str, str]:
        return {"provider": "fake", "model": "fake-detector/1"}


class FakeCapResolver(BaseCapResolver):
    """Reads the same cap on every player of a team, and keeps what it was asked."""

    def __init__(self, error: Exception | None = None, **caps: int | None) -> None:
        self.caps = caps
        self.error = error
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def resolve(
        self,
        selected_crops: SelectedCrops,
        allowed_cap_numbers: list[int],
        cap_color_hint: str | None = None,
        **hints: Any,
    ) -> CapResolutionResult:
        with self._lock:
            self.calls.append(
                {
                    "sheet": selected_crops.contact_sheet_jpeg,
                    "crops": selected_crops.crops,
                    "allowed": allowed_cap_numbers,
                    "color": cap_color_hint,
                }
            )
        if self.error is not None:
            raise self.error
        reply = gemini_reply(self.caps.get(cap_color_hint or ""), 0.95, cap_color_hint)
        usage = GeminiTokenUsage(
            call_count=1, prompt_tokens=500, candidates_tokens=20, total_tokens=520
        )
        result = cap_result_from_raw_response(reply, allowed_cap_numbers)
        return result.model_copy(update={"token_usage": usage})


def protocol_of(
    rows: Sequence[Row],
    snapshot: MatchStudioSnapshot | None = None,
    hints: Sequence[ProtocolUnplacedRosterHint] = (),
) -> ProtocolParseResponse:
    """Return the parsed protocol of a sheet with these rows."""
    request = ProtocolParseRequest(
        studio_snapshot=snapshot or studio_snapshot(), image_base64=image_base64()
    )
    response = FakeProtocolParser(sheet_payload(rows)).parse(request)
    return response.model_copy(update={"unplaced_roster_hints": list(hints)})


def presence(
    match_lineup_id: UUID, start_sec: float, end_sec: float, period: int = 1
) -> DraftPlayerPresence:
    """Return the time of one player in the water."""
    return DraftPlayerPresence(
        id=uuid4(),
        match_lineup_id=match_lineup_id,
        period_number=period,
        time_in_video_sec=start_sec,
        time_out_video_sec=end_sec,
        time_in="2026-12-05T10:00:00Z",
        time_out="2026-12-05T10:08:00Z",
        confidence=1.0,
        source="manual",
    )


# --------------------------------------------------------------------- a made-up match

NOMINAL_SEC = 480.0
PACE = 1.2
_STOPPAGE_BY_CODE: dict[str, tuple[StoppageReason, float]] = {
    "Г": (StoppageReason.GOAL, 40.0),
    "П": (StoppageReason.PENALTY, 30.0),
    "ТА": (StoppageReason.TIMEOUT, 75.0),
}
_ACTION_BY_CODE = {
    "Г": PhysicalAction.GOAL,
    "В": PhysicalAction.EXCLUSION,
    "ВЗ": PhysicalAction.RED_CARD,
    "БЗ": PhysicalAction.RED_CARD,
    "ЧК": PhysicalAction.RED_CARD,
    "П": PhysicalAction.PENALTY_FOUL,
    "НР": PhysicalAction.PENALTY_SAVED,
    "ТА": PhysicalAction.TIMEOUT,
}


def physical(
    action: PhysicalAction,
    color: CapColor | None,
    time_sec: float,
    period: int = 1,
    **values: Any,
) -> PhysicalEvent:
    """Return an action seen in the video."""
    second = values.pop("second", None)
    definition = replace(catalog_by_id()[ACTION_RULES[action].acting], prompt_code=action.value)
    candidate = Pass1EventCandidate(
        **(
            {
                "video_time_sec": time_sec,
                "definition": definition,
                "period_number": period,
                "actor_bbox_normalized": ACTOR_BOX,
                "pool_zone_hint": None,
                "cap_color_hint": color,
                "confidence": 0.9,
            }
            | values
        )
    )
    return PhysicalEvent(action, color, candidate, second)


@dataclass
class FilmedPeriod:
    """The recording of one period in which the clean time runs at a steady pace.

    Every goal, penalty and timeout of the protocol stops the clock for a while.
    """

    number: int
    rows: Sequence[Row]
    start_sec: float
    pace: float = PACE

    def _clean(self, row: Row) -> float:
        minutes, seconds = row[1].split(":")
        return NOMINAL_SEC - int(minutes) * 60 - int(seconds)

    def time_of(self, index: int) -> float:
        """Return when the recording shows the row with this index in the period."""
        clean = self._clean(self.rows[index])
        stopped = sum(
            _STOPPAGE_BY_CODE[row[4]][1] + 0.5
            for row in self.rows[:index]
            if row[4] in _STOPPAGE_BY_CODE
        )
        return round(self.start_sec + self.pace * clean + stopped, 3)

    @property
    def end_sec(self) -> float:
        stopped = sum(
            _STOPPAGE_BY_CODE[row[4]][1] + 0.5 for row in self.rows if row[4] in _STOPPAGE_BY_CODE
        )
        return round(self.start_sec + self.pace * NOMINAL_SEC + stopped, 3)

    def events(self) -> list[PhysicalEvent]:
        return [
            physical(_ACTION_BY_CODE[row[4]], row[2], self.time_of(index), self.number)
            for index, row in enumerate(self.rows)
            if row[4] in _ACTION_BY_CODE
        ]

    def anchors(self) -> list[Pass1AnchorCandidate]:
        found = [anchor(self.start_sec, PERIOD_START, self.number)]
        for index, row in enumerate(self.rows):
            if row[4] in _STOPPAGE_BY_CODE:
                reason, duration = _STOPPAGE_BY_CODE[row[4]]
                start = round(self.time_of(index) + 0.5, 3)
                end = round(start + duration, 3)
                found.append(anchor(start, STOPPAGE_START, self.number, reason))
                found.append(anchor(end, STOPPAGE_END, self.number))
        return [*found, anchor(self.end_sec, PERIOD_END, self.number)]


def film(rows: Sequence[Row], lead_sec: float = 0.0) -> list[FilmedPeriod]:
    """Return one recording per period, one after the other."""
    periods: list[FilmedPeriod] = []
    start = lead_sec
    for number in sorted({row[0] for row in rows}):
        period = FilmedPeriod(number, [row for row in rows if row[0] == number], start)
        periods.append(period)
        start = period.end_sec + lead_sec
    return periods


def periods_of(filmed: Sequence[FilmedPeriod], lead_sec: float = 0.0) -> MatchPeriods:
    return match_periods(*((p.number, p.end_sec - p.start_sec + lead_sec) for p in filmed))


def timeline_of(
    filmed: Sequence[FilmedPeriod], *extra: PhysicalEvent, without: Sequence[int] = ()
) -> PhysicalTimeline:
    """Return what a perfect observer sees; ``without`` drops events by their index."""
    events = [event for period in filmed for event in period.events()]
    kept = [event for index, event in enumerate(events) if index not in without]
    return PhysicalTimeline(
        events=sorted([*kept, *extra], key=lambda event: event.video_time_sec),
        anchors=[a for period in filmed for a in period.anchors()],
    )


def white_defends(
    side: GoalSide | None, source: OrientationSource = OrientationSource.RUNTIME_HINT
) -> MatchOrientation:
    """Return the goals of a match in which white defends this side in period 1."""
    return MatchOrientation(side, 2, source, 1.0 if side else 0.0)


def vision_of(filmed: Sequence[FilmedPeriod], *extra: PhysicalObservation) -> FakeVision:
    """Return a vision model that sees everything in a filmed match, and maybe a bit more."""
    return FakeVision(
        events=[
            *(
                seen(event.video_time_sec, event.action.value, event.acting_color)
                for period in filmed
                for event in period.events()
            ),
            *extra,
        ],
        anchors=[
            heard(item.video_time_sec, item.type, item.stoppage_reason)
            for period in filmed
            for item in period.anchors()
        ],
    )


def recordings_of(filmed: Sequence[FilmedPeriod]) -> list[tuple[int, float]]:
    """Return one clip per period; each starts and ends a few seconds before and after it."""
    borders = [0.0, *(period.end_sec + 3.0 for period in filmed)]
    return [
        (period.number, end - start)
        for period, (start, end) in zip(filmed, pairwise(borders), strict=True)
    ]


def open_play_vision(*events: PhysicalObservation) -> FakeVision:
    """Return a vision model that sees one period of 600 s, stopped from 200 to 240 s."""
    return FakeVision(
        events,
        [
            heard(0.0, PERIOD_START),
            heard(200.0, STOPPAGE_START, StoppageReason.GOAL),
            heard(240.0, STOPPAGE_END),
            heard(599.0, PERIOD_END),
        ],
    )
