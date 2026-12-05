"""Draw the persisted per-frame evidence of a Pass 2 rerun for manual actor-track labelling (#206).

For every field event the renderer writes one image per relevant time (the Pass 1 time and, when
it differs, the anchored time of #205). Each image shows every tracklet box with its track id and
team class, and every ball candidate (kept or rejected with its reason). It reads only the
``frameEvidence`` blocks of ``event_NNN_pass2.json`` and never writes into the debug directory.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from video_analyzer.eval.actor_gate_replay import load_pass2_records
from video_analyzer.pass2.refined_matching import (
    BoxSample,
    CandidateSample,
    FrameEvidence,
    TrackEvidence,
)
from video_analyzer.pass2.team_classifier import TeamClass

FrameSource = Callable[[float, int, int], "np.ndarray | None"]
"""``(time_sec, frame_width, frame_height) -> BGR frame`` (``None``: no frame at that time)."""

_PASS1_LABEL = "pass1"
_ANCHORED_LABEL = "anchored"
_SAME_TIME_TOLERANCE_SEC = 1e-6
_MIN_ANCHOR_SHIFT_SEC = 0.05
_BACKGROUND_GRAY = 40
_FONT = cv2.FONT_HERSHEY_SIMPLEX
_FONT_SCALE = 0.6
_THICKNESS = 2
_LABEL_OFFSET_PX = 6
_HEADER_ORIGIN = (12, 28)
_BALL_KEPT_COLOR = (255, 255, 0)
_BALL_REJECTED_COLOR = (255, 0, 255)
_EXCLUDED_COLOR = (128, 128, 128)
_TEAM_COLORS: dict[TeamClass, tuple[int, int, int]] = {
    TeamClass.TRACKED: (0, 200, 0),
    TeamClass.OPPONENT: (0, 0, 255),
    TeamClass.GOALKEEPER: (0, 215, 255),
    TeamClass.UNKNOWN: (200, 200, 200),
}
_TEXT_COLOR = (255, 255, 255)


class OverlayError(ValueError):
    """Raised when the overlay inputs or output location are unusable."""


@dataclass(slots=True)
class OverlayReport:
    """Images written and the events that had nothing to draw."""

    written: list[Path] = field(default_factory=list)
    skipped: dict[int, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _FrameContent:
    """Everything the evidence recorded on the frame nearest to one time."""

    tracks: tuple[tuple[TrackEvidence, BoxSample], ...]
    balls: tuple[CandidateSample, ...]
    excluded: tuple[CandidateSample, ...]
    video_time_sec: float | None = None
    """Video time of the selected frame (``None`` when the evidence has no samples)."""


def check_output_dir(debug_dir: Path, out_dir: Path) -> str | None:
    """An error message when ``out_dir`` is, or sits inside, the debug directory; else ``None``."""
    source, target = debug_dir.resolve(), out_dir.resolve()
    if target == source or source in target.parents:
        return "--out-dir must be outside the rerun debug directory (it is never modified)."
    return None


def render_frame_evidence(
    debug_dir: Path,
    out_dir: Path,
    frame_source: FrameSource | None = None,
    events: Collection[int] | None = None,
) -> OverlayReport:
    """Write the overlay images of every (or the selected) event of ``debug_dir``.

    Args:
        debug_dir: A Pass 2 debug directory (read only).
        out_dir: Where the PNG files go; created when missing.
        frame_source: Supplies the video frame to draw on; ``None`` draws on a blank canvas.
        events: 1-based event indices to render; ``None`` renders every event.

    Raises:
        OverlayError: When ``out_dir`` lies inside ``debug_dir`` or a record is unreadable.
    """
    problem = check_output_dir(debug_dir, out_dir)
    if problem is not None:
        raise OverlayError(problem)
    try:
        records = load_pass2_records(debug_dir)
    except (OSError, ValueError) as exc:
        raise OverlayError(str(exc)) from exc
    report = OverlayReport()
    for index in sorted(records):
        if events is None or index in events:
            _render_record(index, records[index], out_dir, frame_source, report)
    return report


def _render_record(
    index: int,
    record: dict[str, Any],
    out_dir: Path,
    frame_source: FrameSource | None,
    report: OverlayReport,
) -> None:
    payload = record.get("frameEvidence")
    if not isinstance(payload, dict):
        report.skipped[index] = "no frameEvidence (goalkeeper role or no tracking)"
        return
    try:
        evidence = FrameEvidence.from_dict(payload)
    except ValueError as exc:
        report.skipped[index] = f"invalid frameEvidence: {exc}"
        return
    out_dir.mkdir(parents=True, exist_ok=True)
    name = str(record.get("eventName") or "event")
    for label, time_sec in overlay_times(evidence):
        image = draw_overlay(
            evidence, time_sec, frame_source, _header(index, name, label, evidence)
        )
        path = out_dir / f"event_{index:03d}_{label}.png"
        if not cv2.imwrite(str(path), image):
            raise OverlayError(f"Cannot write overlay image {path}.")
        report.written.append(path)


def overlay_times(evidence: FrameEvidence) -> list[tuple[str, float]]:
    """The times to draw: Pass 1, plus the anchored time when it moved."""
    times = [(_PASS1_LABEL, evidence.hint.event_time_sec)]
    anchor = evidence.anchor
    if anchor is not None and abs(anchor.refined_time_sec - anchor.pass1_time_sec) > (
        _MIN_ANCHOR_SHIFT_SEC
    ):
        times.append((_ANCHORED_LABEL, anchor.refined_time_sec))
    return times


def _header(index: int, name: str, label: str, evidence: FrameEvidence) -> str:
    anchor = evidence.anchor
    times = f"pass1={evidence.hint.event_time_sec:.2f}s"
    if anchor is not None:
        times += f" anchored={anchor.refined_time_sec:.2f}s [{anchor.source}]"
    return f"e{index:02d} {name} ({label} frame) {times}"


def draw_overlay(
    evidence: FrameEvidence,
    time_sec: float,
    frame_source: FrameSource | None,
    header: str,
) -> np.ndarray:
    """Draw every box recorded on the frame nearest to ``time_sec`` on its video frame."""
    content = frame_content(evidence, time_sec)
    frame_time = content.video_time_sec if content.video_time_sec is not None else time_sec
    image = _base_image(evidence, frame_time, frame_source)
    header = _with_frame_time(header, time_sec, frame_time)
    for track, sample in content.tracks:
        color = _TEAM_COLORS.get(track.team_class, _TEAM_COLORS[TeamClass.UNKNOWN])
        _draw_box(image, sample.bbox, color, f"T{track.track_id} {track.team_class.value}")
    for candidate in content.balls:
        _draw_ball(image, candidate)
    for candidate in content.excluded:
        reason = candidate.reject_reason.value if candidate.reject_reason else "excluded"
        _draw_box(image, candidate.sample.bbox, _EXCLUDED_COLOR, f"player {reason}")
    cv2.putText(image, header, _HEADER_ORIGIN, _FONT, _FONT_SCALE, _TEXT_COLOR, _THICKNESS)
    return image


def _with_frame_time(header: str, requested_sec: float, frame_sec: float) -> str:
    """Name the time of the drawn boxes whenever it is not the requested time."""
    if abs(frame_sec - requested_sec) <= _SAME_TIME_TOLERANCE_SEC:
        return header
    return f"{header} [requested {requested_sec:.2f}s, boxes of {frame_sec:.2f}s]"


def _base_image(
    evidence: FrameEvidence, time_sec: float, frame_source: FrameSource | None
) -> np.ndarray:
    width, height = evidence.frame_width, evidence.frame_height
    frame = frame_source(time_sec, width, height) if frame_source is not None else None
    if frame is not None:
        return frame.copy()
    return np.full((height, width, 3), _BACKGROUND_GRAY, dtype=np.uint8)


def frame_content(evidence: FrameEvidence, time_sec: float) -> _FrameContent:
    """The boxes of the sampled frame whose time is nearest to ``time_sec``."""
    scene = evidence.scene
    balls = (
        scene.ball_candidates
        if scene is not None
        else tuple(CandidateSample(sample) for sample in evidence.ball)
    )
    excluded = scene.excluded_players if scene is not None else ()
    nearest = _nearest_sample(evidence, balls, excluded, time_sec)
    if nearest is None:
        return _FrameContent((), (), ())
    frame_index = nearest.frame_index
    return _FrameContent(
        tracks=tuple(
            (track, sample)
            for track in evidence.tracks
            for sample in track.samples
            if sample.frame_index == frame_index
        ),
        balls=tuple(c for c in balls if c.sample.frame_index == frame_index),
        excluded=tuple(c for c in excluded if c.sample.frame_index == frame_index),
        video_time_sec=nearest.video_time_sec,
    )


def _nearest_sample(
    evidence: FrameEvidence,
    balls: Iterable[CandidateSample],
    excluded: Iterable[CandidateSample],
    time_sec: float,
) -> BoxSample | None:
    samples = [
        *(sample for track in evidence.tracks for sample in track.samples),
        *(candidate.sample for candidate in balls),
        *(candidate.sample for candidate in excluded),
    ]
    if not samples:
        return None
    return min(samples, key=lambda sample: abs(sample.video_time_sec - time_sec))


def _draw_ball(image: np.ndarray, candidate: CandidateSample) -> None:
    rejected = candidate.reject_reason is not None
    color = _BALL_REJECTED_COLOR if rejected else _BALL_KEPT_COLOR
    verdict = candidate.reject_reason.value if candidate.reject_reason else "kept"
    _draw_box(
        image, candidate.sample.bbox, color, f"ball {verdict} {candidate.sample.confidence:.2f}"
    )


def _draw_box(
    image: np.ndarray,
    bbox: tuple[float, float, float, float],
    color: tuple[int, int, int],
    label: str,
) -> None:
    x1, y1, x2, y2 = (int(round(value)) for value in bbox)
    cv2.rectangle(image, (x1, y1), (x2, y2), color, _THICKNESS)
    origin = (x1, max(_LABEL_OFFSET_PX * 2, y1 - _LABEL_OFFSET_PX))
    cv2.putText(image, label, origin, _FONT, _FONT_SCALE, color, _THICKNESS)
